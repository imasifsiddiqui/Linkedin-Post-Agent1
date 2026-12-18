import os
import re
import json
import time
import uuid
import sqlite3
import secrets
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests
import streamlit as st
from dotenv import load_dotenv
from groq import Groq

load_dotenv()

# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------
APP_TITLE = "LinkedIn Post Agent"
DB_PATH = os.getenv("DATABASE_PATH", "linkedin_posts.db")
LINKEDIN_AUTHORIZE_URL = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
LINKEDIN_POSTS_URL = "https://api.linkedin.com/rest/posts"

def get_setting(name: str, default: str = "") -> str:
    """Read Streamlit secrets first, then environment variables."""
    try:
        value = st.secrets.get(name, None)
        if value is not None and str(value).strip():
            return str(value).strip()
    except Exception:
        pass
    return os.getenv(name, default).strip()

GROQ_API_KEY = get_setting("GROQ_API_KEY")
GROQ_MODEL = get_setting("GROQ_MODEL", "llama-3.3-70b-versatile")
LINKEDIN_CLIENT_ID = get_setting("LINKEDIN_CLIENT_ID")
LINKEDIN_CLIENT_SECRET = get_setting("LINKEDIN_CLIENT_SECRET")
LINKEDIN_REDIRECT_URI = get_setting("LINKEDIN_REDIRECT_URI")
LINKEDIN_VERSION = get_setting("LINKEDIN_VERSION")
APP_PASSWORD = get_setting("APP_PASSWORD")

# ---------------------------------------------------------------------
# Page setup and styling
# ---------------------------------------------------------------------
st.set_page_config(
    page_title=APP_TITLE,
    page_icon="✍️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
      .block-container {max-width: 1180px; padding-top: 2rem; padding-bottom: 3rem;}
      .hero {
        padding: 1.35rem 1.5rem; border-radius: 16px;
        background: linear-gradient(115deg, #0A66C2 0%, #174A7E 100%);
        color: white; margin-bottom: 1.2rem;
      }
      .hero h1 {color: white; margin: 0 0 .35rem 0;}
      .hero p {color: #eaf3fb; margin: 0;}
      .post-preview {
        border: 1px solid #d8dee8; border-radius: 12px;
        padding: 1.1rem; background: var(--secondary-background-color);
        white-space: pre-wrap; line-height: 1.55;
      }
      .muted {color: #7b8492; font-size: .9rem;}
      div.stButton > button {border-radius: 9px;}
    </style>
    """,
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL,
                generated_content TEXT NOT NULL,
                final_content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Draft',
                linkedin_post_id TEXT,
                error_message TEXT
            )
            """
        )
        conn.commit()

def save_post(topic: str, generated: str, final: str, status: str = "Draft",
              linkedin_post_id: str = None, error_message: str = None) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with db_connect() as conn:
        cur = conn.execute(
            """INSERT INTO posts
               (topic, generated_content, final_content, created_at, status,
                linkedin_post_id, error_message)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (topic, generated, final, now, status, linkedin_post_id, error_message),
        )
        conn.commit()
        return int(cur.lastrowid)

def update_post(post_id: int, final: str, status: str = None,
                linkedin_post_id: str = None, error_message: str = None):
    with db_connect() as conn:
        if status is None:
            conn.execute("UPDATE posts SET final_content=? WHERE id=?", (final, post_id))
        else:
            conn.execute(
                """UPDATE posts SET final_content=?, status=?, linkedin_post_id=?,
                   error_message=? WHERE id=?""",
                (final, status, linkedin_post_id, error_message, post_id),
            )
        conn.commit()

def get_posts(limit: int = 200):
    with db_connect() as conn:
        return conn.execute(
            "SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

def delete_post(post_id: int):
    with db_connect() as conn:
        conn.execute("DELETE FROM posts WHERE id=?", (post_id,))
        conn.commit()

init_db()

# ---------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------
DEFAULTS = {
    "current_post": "",
    "generated_post": "",
    "current_topic": "",
    "current_db_id": None,
    "linkedin_token": None,
    "linkedin_person_urn": None,
    "linkedin_name": None,
    "linkedin_expires_at": None,
    "oauth_state": None,
    "publish_confirm": False,
    "login_ok": False,
}
for key, value in DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value

# ---------------------------------------------------------------------
# Optional app-level password gate
# ---------------------------------------------------------------------
if APP_PASSWORD and not st.session_state.login_ok:
    st.title("🔐 LinkedIn Post Agent")
    with st.form("app_login"):
        entered = st.text_input("Application password", type="password")
        submitted = st.form_submit_button("Continue", type="primary")
    if submitted:
        if secrets.compare_digest(entered, APP_PASSWORD):
            st.session_state.login_ok = True
            st.rerun()
        else:
            st.error("Incorrect password.")
    st.stop()

# ---------------------------------------------------------------------
# LinkedIn OAuth helpers
# ---------------------------------------------------------------------
def linkedin_configured() -> bool:
    return all([
        LINKEDIN_CLIENT_ID,
        LINKEDIN_CLIENT_SECRET,
        LINKEDIN_REDIRECT_URI,
        LINKEDIN_VERSION,
    ])

def begin_linkedin_oauth():
    if not linkedin_configured():
        st.error(
            "LinkedIn settings are incomplete. Add LINKEDIN_CLIENT_ID, "
            "LINKEDIN_CLIENT_SECRET, LINKEDIN_REDIRECT_URI and LINKEDIN_VERSION "
            "to your local .env file or Streamlit secrets."
        )
        return
    state = secrets.token_urlsafe(24)
    st.session_state.oauth_state = state
    params = {
        "response_type": "code",
        "client_id": LINKEDIN_CLIENT_ID,
        "redirect_uri": LINKEDIN_REDIRECT_URI,
        "state": state,
        "scope": "openid profile w_member_social",
    }
    st.link_button(
        "Continue to LinkedIn",
        f"{LINKEDIN_AUTHORIZE_URL}?{urlencode(params)}",
        type="primary",
        use_container_width=True,
    )

def process_linkedin_callback():
    """Exchange OAuth code once and keep the token only in this browser session."""
    qp = st.query_params
    code = qp.get("code")
    returned_state = qp.get("state")
    oauth_error = qp.get("error")

    if oauth_error:
        description = qp.get("error_description", "LinkedIn authorization was denied.")
        st.error(f"LinkedIn authorization failed: {description}")
        st.query_params.clear()
        return

    if not code:
        return

    expected_state = st.session_state.get("oauth_state")
    if not expected_state or not returned_state or not secrets.compare_digest(
        str(expected_state), str(returned_state)
    ):
        st.error("OAuth state validation failed. Please connect to LinkedIn again.")
        st.session_state.oauth_state = None
        st.query_params.clear()
        return

    try:
        token_response = requests.post(
            LINKEDIN_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LINKEDIN_REDIRECT_URI,
                "client_id": LINKEDIN_CLIENT_ID,
                "client_secret": LINKEDIN_CLIENT_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        if not token_response.ok:
            st.error(f"LinkedIn token exchange failed (HTTP {token_response.status_code}).")
            st.session_state.oauth_state = None
            st.query_params.clear()
            return

        token_data = token_response.json()
        access_token = token_data.get("access_token")
        if not access_token:
            st.error("LinkedIn did not return an access token.")
            st.session_state.oauth_state = None
            st.query_params.clear()
            return

        profile_response = requests.get(
            LINKEDIN_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )
        if not profile_response.ok:
            st.error(
                "Access token was received, but LinkedIn profile lookup failed. "
                "Check that the OpenID Connect product/scopes are enabled."
            )
            st.session_state.oauth_state = None
            st.query_params.clear()
            return

        profile = profile_response.json()
        member_sub = profile.get("sub")
        if not member_sub:
            st.error("LinkedIn user profile did not include a member identifier.")
            st.session_state.oauth_state = None
            st.query_params.clear()
            return

        st.session_state.linkedin_token = access_token
        st.session_state.linkedin_person_urn = f"urn:li:person:{member_sub}"
        st.session_state.linkedin_name = profile.get("name") or "LinkedIn member"
        expires_in = int(token_data.get("expires_in", 0))
        st.session_state.linkedin_expires_at = time.time() + expires_in if expires_in else None
        st.session_state.oauth_state = None
        st.success(f"LinkedIn connected as {st.session_state.linkedin_name}.")
    except requests.RequestException:
        st.error("Could not contact LinkedIn. Check your connection and try again.")
    except (ValueError, TypeError):
        st.error("LinkedIn returned an unexpected response.")
    finally:
        # Remove authorization code from the browser URL after processing.
        st.query_params.clear()

def linkedin_token_valid() -> bool:
    token = st.session_state.get("linkedin_token")
    expiry = st.session_state.get("linkedin_expires_at")
    if not token:
        return False
    if expiry and time.time() >= expiry:
        st.session_state.linkedin_token = None
        st.session_state.linkedin_person_urn = None
        st.session_state.linkedin_name = None
        st.session_state.linkedin_expires_at = None
        return False
    return True

def publish_to_linkedin(text: str):
    if not linkedin_token_valid():
        raise RuntimeError("Your LinkedIn session is missing or expired. Reconnect your account.")
    if not LINKEDIN_VERSION or not re.fullmatch(r"\d{6}", LINKEDIN_VERSION):
        raise RuntimeError("Set LINKEDIN_VERSION to a currently supported YYYYMM version.")
    if not text.strip():
        raise ValueError("The post cannot be empty.")

    payload = {
        "author": st.session_state.linkedin_person_urn,
        "commentary": text.strip(),
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED"},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    headers = {
        "Authorization": f"Bearer {st.session_state.linkedin_token}",
        "Content-Type": "application/json",
        "X-Restli-Protocol-Version": "2.0.0",
        "Linkedin-Version": LINKEDIN_VERSION,
    }
    response = requests.post(
        LINKEDIN_POSTS_URL, headers=headers, json=payload, timeout=30
    )
    if response.status_code not in (200, 201):
        # Do not display the response body; it may contain implementation details.
        if response.status_code == 401:
            raise RuntimeError("LinkedIn rejected the access token. Reconnect your account.")
        if response.status_code == 403:
            raise RuntimeError(
                "LinkedIn denied publishing. Confirm the Share on LinkedIn product "
                "and w_member_social permission are approved for your app."
            )
        raise RuntimeError(f"LinkedIn publishing failed (HTTP {response.status_code}).")
    post_id = response.headers.get("x-restli-id") or response.headers.get("X-RestLi-Id")
    if not post_id:
        try:
            post_id = response.json().get("id")
        except ValueError:
            post_id = None
    return post_id or "Created (LinkedIn did not return a post ID)"

# ---------------------------------------------------------------------
# Groq helpers
# ---------------------------------------------------------------------
def groq_generate(topic, industry, post_type, tone, length, language, instructions,
                  existing_text=None, action=None):
    if not GROQ_API_KEY:
        raise RuntimeError("Missing GROQ_API_KEY. Add it to .env or Streamlit secrets.")
    client = Groq(api_key=GROQ_API_KEY)

    length_guide = {
        "Short": "approximately 80–130 words",
        "Medium": "approximately 150–230 words",
        "Long": "approximately 250–350 words",
    }
    if action:
        system_prompt = (
            "You are an expert LinkedIn editor. Revise the supplied post according "
            "to the requested change. Preserve the author's meaning and factual claims. "
            "Do not invent facts, figures, OEM limits, or technical specifications. "
            "Return only the revised post, including relevant hashtags."
        )
        user_prompt = (
            f"Requested edit: {action}\n\n"
            f"Topic: {topic}\nIndustry: {industry}\n\n"
            f"Existing post:\n{existing_text}\n\n"
            f"Additional instructions: {instructions or 'None'}"
        )
    else:
        system_prompt = (
            "You are a technically careful LinkedIn content writer. Create a natural, "
            "credible, ready-to-publish LinkedIn post. Never fabricate specifications, "
            "measurements, operating limits, standards, incidents, or OEM guidance. "
            "If the topic lacks evidence, stay general and qualify uncertainty. "
            "Avoid clickbait, generic motivational filler, and excessive emojis. "
            "Use short paragraphs. Include an engaging headline, a strong opening, "
            "useful practical insight, a discussion question, and 5–8 relevant hashtags. "
            "Return only the post text."
        )
        user_prompt = f"""
Create a LinkedIn post using these requirements:

Topic: {topic}
Industry: {industry}
Post type: {post_type}
Tone: {tone}
Length: {length} ({length_guide[length]})
Language: {language}
Additional instructions: {instructions or "None"}

For technical subjects, distinguish general operating practice from plant-specific
or OEM-specific instructions. Do not invent values or claim a procedure is universal.
"""
    completion = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.7,
        max_tokens=1200,
    )
    result = completion.choices[0].message.content
    if not result or not result.strip():
        raise RuntimeError("Groq returned an empty response. Please try again.")
    return result.strip()

def safe_error_message(exc: Exception) -> str:
    # Keep provider exceptions useful without printing keys, tokens, or raw response bodies.
    message = str(exc)
    for secret in (GROQ_API_KEY, LINKEDIN_CLIENT_SECRET, st.session_state.get("linkedin_token") or ""):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return message[:500]

# ---------------------------------------------------------------------
# Handle OAuth redirect before drawing main UI
# ---------------------------------------------------------------------
if st.query_params.get("code") or st.query_params.get("error"):
    process_linkedin_callback()

# ---------------------------------------------------------------------
# Sidebar navigation
# ---------------------------------------------------------------------
with st.sidebar:
    st.markdown("## ✍️ LinkedIn Post Agent")
    st.caption("Generate, edit, save and publish professional posts.")
    page = st.radio(
        "Navigation",
        ["Dashboard", "Generate Post", "Post History", "LinkedIn Account", "Settings"],
        label_visibility="collapsed",
    )
    st.divider()
    if linkedin_token_valid():
        st.success(f"Connected: {st.session_state.linkedin_name}")
    else:
        st.warning("LinkedIn not connected")
    st.caption("MVP • Groq + Streamlit + LinkedIn API")

# ---------------------------------------------------------------------
# Reusable post editor and preview
# ---------------------------------------------------------------------
def render_post_metrics(text: str):
    words = len(text.split())
    hashtags = len(re.findall(r"(?<!\w)#\w+", text))
    c1, c2, c3 = st.columns(3)
    c1.metric("Characters", f"{len(text):,}")
    c2.metric("Words", f"{words:,}")
    c3.metric("Hashtags", hashtags)

def render_current_post():
    if not st.session_state.current_post:
        st.info("Generate a post or open a saved draft to begin editing.")
        return

    st.subheader("Edit your post")
    edited = st.text_area(
        "Post content",
        key="current_post",
        height=330,
        help="Review all technical statements before publishing.",
    )
    render_post_metrics(edited)
    with st.expander("LinkedIn-style preview", expanded=True):
        st.markdown(
            f'<div class="post-preview">{edited.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(chr(10), "<br>")}</div>',
            unsafe_allow_html=True,
        )

    action_labels = [
        "Improve Writing",
        "Make More Professional",
        "Simplify Language",
        "Shorten Post",
        "Expand Post",
        "Add Technical Detail",
    ]
    action_map = {
        "Improve Writing": "Improve clarity, flow, and engagement without changing facts.",
        "Make More Professional": "Make the language more professional and polished.",
        "Simplify Language": "Rewrite in clear, simple English while retaining technical meaning.",
        "Shorten Post": "Make the post more concise while preserving the key message.",
        "Expand Post": "Expand with useful explanation, without adding unsupported claims.",
        "Add Technical Detail": "Add relevant technical context, but do not invent specifications or operating limits.",
    }
    cols = st.columns(3)
    for idx, label in enumerate(action_labels):
        if cols[idx % 3].button(label, key=f"edit_{idx}", use_container_width=True):
            try:
                with st.spinner("Improving your post with Groq..."):
                    revised = groq_generate(
                        st.session_state.current_topic or "LinkedIn post",
                        "General Professional", "Informative", "Professional",
                        "Medium", "English", "",
                        existing_text=st.session_state.current_post,
                        action=action_map[label],
                    )
                st.session_state.current_post = revised
                st.rerun()
            except Exception as exc:
                st.error(safe_error_message(exc))

    b1, b2, b3 = st.columns(3)
    b1.download_button(
        "⬇️ Download post as TXT",
        data=edited,
        file_name="linkedin_post.txt",
        mime="text/plain",
        use_container_width=True,
    )
    if b2.button("💾 Save draft", use_container_width=True):
        if st.session_state.current_db_id:
            update_post(st.session_state.current_db_id, edited)
            st.success("Draft updated.")
        else:
            post_id = save_post(
                st.session_state.current_topic or "Untitled",
                st.session_state.generated_post or edited,
                edited,
                "Draft",
            )
            st.session_state.current_db_id = post_id
            st.success("Draft saved.")
    if b3.button("📤 Prepare to publish", type="primary", use_container_width=True):
        if not edited.strip():
            st.warning("Write some content before publishing.")
        elif not linkedin_token_valid():
            st.warning("Connect your LinkedIn account first.")
        else:
            st.session_state.publish_confirm = True

    if st.session_state.publish_confirm:
        st.warning("You are about to publish this text publicly on your LinkedIn profile.")
        confirm_col, cancel_col = st.columns(2)
        if confirm_col.button("Confirm and publish", type="primary", use_container_width=True):
            try:
                with st.spinner("Publishing to LinkedIn..."):
                    linkedin_id = publish_to_linkedin(edited)
                if st.session_state.current_db_id:
                    update_post(
                        st.session_state.current_db_id, edited, "Published",
                        str(linkedin_id), None
                    )
                else:
                    st.session_state.current_db_id = save_post(
                        st.session_state.current_topic or "Untitled",
                        st.session_state.generated_post or edited,
                        edited, "Published", str(linkedin_id), None
                    )
                st.session_state.publish_confirm = False
                st.success("LinkedIn confirmed that your post was created.")
                st.code(str(linkedin_id))
            except Exception as exc:
                error = safe_error_message(exc)
                if st.session_state.current_db_id:
                    update_post(
                        st.session_state.current_db_id, edited, "Failed", None, error
                    )
                else:
                    st.session_state.current_db_id = save_post(
                        st.session_state.current_topic or "Untitled",
                        st.session_state.generated_post or edited,
                        edited, "Failed", None, error
                    )
                st.session_state.publish_confirm = False
                st.error(error)
        if cancel_col.button("Cancel", use_container_width=True):
            st.session_state.publish_confirm = False
            st.rerun()

# ---------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------
if page == "Dashboard":
    st.markdown(
        f'<div class="hero"><h1>✍️ {APP_TITLE}</h1>'
        '<p>Your AI writing assistant for professional LinkedIn content.</p></div>',
        unsafe_allow_html=True,
    )
    posts = get_posts()
    generated_count = len(posts)
    published_count = sum(1 for p in posts if p["status"] == "Published")
    drafts_count = sum(1 for p in posts if p["status"] == "Draft")
    m1, m2, m3 = st.columns(3)
    m1.metric("Saved posts", generated_count)
    m2.metric("Published posts", published_count)
    m3.metric("Drafts", drafts_count)

    st.subheader("Get started")
    left, right = st.columns(2)
    with left:
        st.markdown("### ✨ Generate content")
        st.write("Turn a topic or professional experience into a polished LinkedIn post.")
        if st.button("Create a LinkedIn post", type="primary", use_container_width=True):
            st.session_state["nav_target"] = "Generate Post"
            st.info("Select **Generate Post** in the sidebar.")
    with right:
        st.markdown("### 🔗 LinkedIn connection")
        if linkedin_token_valid():
            st.success(f"Connected as {st.session_state.linkedin_name}")
        else:
            st.write("Connect your LinkedIn account to publish posts from this app.")
            if st.button("Open LinkedIn settings", use_container_width=True):
                st.info("Select **LinkedIn Account** in the sidebar.")

    st.subheader("Recent posts")
    if posts:
        for post in posts[:5]:
            with st.container(border=True):
                st.markdown(f"**{post['topic']}** · {post['status']}")
                st.caption(post["created_at"])
                st.write(post["final_content"][:260] + ("..." if len(post["final_content"]) > 260 else ""))
    else:
        st.info("Your saved drafts and published posts will appear here.")

elif page == "Generate Post":
    st.title("✨ Generate a LinkedIn post")
    st.write("Choose your topic and writing preferences. Groq will create a draft for review.")
    with st.form("generate_form"):
        topic = st.text_input(
            "Post topic *",
            placeholder="Example: Gas turbine operations and daily monitoring",
        )
        industry_options = [
            "Power Generation", "Electrical Engineering", "Mechanical Engineering",
            "Instrumentation and Control", "Renewable Energy", "General Professional",
            "Custom Industry",
        ]
        industry = st.selectbox("Industry", industry_options)
        custom_industry = ""
        if industry == "Custom Industry":
            custom_industry = st.text_input("Enter your industry")
        post_type = st.selectbox(
            "Post type",
            [
                "Educational", "Technical", "Informative", "Professional Achievement",
                "Industry News", "Personal Experience", "Career Development",
                "Safety Awareness", "Lessons Learned",
            ],
        )
        tone = st.selectbox(
            "Writing tone",
            [
                "Professional", "Technical", "Educational", "Conversational",
                "Inspirational", "Thought Leadership",
            ],
        )
        length = st.select_slider("Post length", options=["Short", "Medium", "Long"], value="Medium")
        language = st.radio("Language", ["English", "Simple English"], horizontal=True)
        instructions = st.text_area(
            "Additional instructions (optional)",
            placeholder="Mention practical lessons, keep the language easy to understand...",
        )
        submitted = st.form_submit_button(
            "🚀 Generate LinkedIn Post", type="primary", use_container_width=True
        )

    if submitted:
        if not topic.strip():
            st.warning("Please enter a topic.")
        else:
            selected_industry = custom_industry.strip() if industry == "Custom Industry" else industry
            if not selected_industry:
                st.warning("Please enter your custom industry.")
            else:
                try:
                    with st.spinner("Creating your LinkedIn post..."):
                        generated = groq_generate(
                            topic.strip(), selected_industry, post_type, tone,
                            length, language, instructions.strip()
                        )
                    st.session_state.current_topic = topic.strip()
                    st.session_state.generated_post = generated
                    st.session_state.current_post = generated
                    st.session_state.current_db_id = None
                    st.session_state.publish_confirm = False
                    st.success("Your post is ready. Review and edit it below.")
                except Exception as exc:
                    st.error(safe_error_message(exc))

    if st.session_state.current_post:
        st.divider()
        render_current_post()

elif page == "Post History":
    st.title("🗂️ Post history")
    posts = get_posts()
    if not posts:
        st.info("No saved posts yet. Generate a post and select Save draft.")
    else:
        for post in posts:
            label = f"{post['topic']}  |  {post['status']}  |  {post['created_at'][:19]}"
            with st.expander(label):
                st.text_area(
                    "Saved content",
                    value=post["final_content"],
                    height=180,
                    key=f"history_text_{post['id']}",
                )
                if post["linkedin_post_id"]:
                    st.caption(f"LinkedIn post reference: {post['linkedin_post_id']}")
                if post["error_message"]:
                    st.error(post["error_message"])
                c1, c2 = st.columns(2)
                if c1.button("Open in editor", key=f"open_{post['id']}", use_container_width=True):
                    st.session_state.current_topic = post["topic"]
                    st.session_state.generated_post = post["generated_content"]
                    st.session_state.current_post = post["final_content"]
                    st.session_state.current_db_id = post["id"]
                    st.info("Draft loaded. Select Generate Post in the sidebar to edit or publish.")
                if c2.button("Delete record", key=f"delete_{post['id']}", use_container_width=True):
                    delete_post(post["id"])
                    if st.session_state.current_db_id == post["id"]:
                        st.session_state.current_db_id = None
                    st.rerun()

elif page == "LinkedIn Account":
    st.title("🔗 LinkedIn account")
    st.write("Connect your personal LinkedIn profile to publish approved text posts.")
    if linkedin_token_valid():
        st.success(f"Connected as **{st.session_state.linkedin_name}**")
        st.caption(f"Member reference: {st.session_state.linkedin_person_urn}")
        if st.session_state.linkedin_expires_at:
            remaining = max(0, int(st.session_state.linkedin_expires_at - time.time()))
            st.caption(f"Access token expires in approximately {remaining // 3600} hours.")
        if st.button("Disconnect LinkedIn", type="secondary"):
            for key in ("linkedin_token", "linkedin_person_urn", "linkedin_name", "linkedin_expires_at"):
                st.session_state[key] = None
            st.success("Disconnected from LinkedIn for this browser session.")
            st.rerun()
    else:
        st.warning("No LinkedIn account is connected in this browser session.")
        if st.button("Connect LinkedIn Account", type="primary"):
            begin_linkedin_oauth()
    st.divider()
    st.markdown("**Required LinkedIn configuration**")
    st.code(
        "LinkedIn Developer App → Share on LinkedIn product\n"
        "OAuth scopes: openid profile w_member_social\n"
        "Redirect URL: exactly match LINKEDIN_REDIRECT_URI"
    )
    if not linkedin_configured():
        st.info("Complete the LinkedIn settings before connecting.")

elif page == "Settings":
    st.title("⚙️ Settings")
    st.markdown("### AI configuration")
    st.write(f"Groq API key: {'Configured' if GROQ_API_KEY else 'Missing'}")
    st.write(f"Groq model: `{GROQ_MODEL}`")
    st.markdown("### LinkedIn configuration")
    for name, value in [
        ("Client ID", LINKEDIN_CLIENT_ID),
        ("Client secret", LINKEDIN_CLIENT_SECRET),
        ("Redirect URI", LINKEDIN_REDIRECT_URI),
        ("LinkedIn API version", LINKEDIN_VERSION),
    ]:
        st.write(f"{name}: {'Configured' if value else 'Missing'}")
    st.caption("Secret values are intentionally not displayed.")
    st.markdown("### Data and privacy")
    st.write(
        "This MVP stores post history in a local SQLite database. On Streamlit "
        "Community Cloud, local files may not be durable across restarts or redeploys. "
        "Use this MVP for personal testing; do not treat local SQLite as a production "
        "multi-user database."
    )
    st.write(
        "LinkedIn access tokens are held in Streamlit's browser session state and are "
        "not written to SQLite. A page reload, new browser session, or app restart may "
        "require you to reconnect."
    )
    st.markdown("### Security")
    st.write(
        "For a public deployment, set APP_PASSWORD in Streamlit secrets to restrict "
        "access. This is a simple shared password gate, not individual user accounts."
    )

st.divider()
st.caption(
    "Always verify technical statements and review the final wording before publishing. "
    "Publishing is performed only after you confirm."
)
