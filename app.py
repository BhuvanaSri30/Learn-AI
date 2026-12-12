from functools import wraps
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from youtube_transcript_api import NoTranscriptFound, YouTubeTranscriptApi
from docx import Document
import google.genai as genai
from google.genai import types as genai_types
from io import BytesIO
import hmac
import json
import os
import re
import requests
import secrets
import time

import learning_store as store


app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=32 * 1024 * 1024,
)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
MODEL_NAME = os.environ.get("GEMINI_MODEL", "models/gemini-2.5-flash")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

TRANSCRIPT_LANGUAGES = ("en", "te", "hi", "ta")
QUIZ_DIFFICULTIES = {
    "Easy": "Keep the questions simple and fact-based. Focus on clear ideas, key definitions, and direct understanding.",
    "Medium": "Use a balanced level of challenge. Ask questions that connect core ideas, explanations, and examples.",
    "Hard": "Make the questions analytical and demanding, including comparisons, cause-and-effect reasoning, and nuanced details.",
}
MAX_DOCUMENTS_PER_REQUEST = 10
VIDEO_TRANSCRIPT_PROMPT = (
    "Transcribe the intelligible spoken words from the actual video content as "
    "completely and verbatim as possible, in chronological order. "
    "Preserve the spoken language. Do not summarize, infer, or use the video's title, "
    "description, or other metadata. If you cannot access or understand the video's "
    "spoken content, return exactly VIDEO_CONTENT_UNAVAILABLE."
)


class YouTubeTranscriptBlocked(ValueError):
    pass


class YouTubeTranscriptUnavailable(ValueError):
    pass


def is_temporary_model_error(error):
    error_text = str(error).lower()
    return any(
        marker in error_text
        for marker in ("503", "unavailable", "high demand", "try again later")
    )


def generate_content_with_retry(prompt, retries=3):
    if client is None:
        raise ValueError(
            "GEMINI_API_KEY is not set. Set the environment variable GEMINI_API_KEY and restart the app."
        )

    last_error = None
    for attempt in range(retries):
        try:
            return client.models.generate_content(model=MODEL_NAME, contents=[prompt])
        except Exception as exc:
            last_error = exc
            if not is_temporary_model_error(exc) or attempt == retries - 1:
                break
            time.sleep(2 ** attempt)

    if is_temporary_model_error(last_error):
        raise ValueError(
            "Gemini model is temporarily busy. Please wait and try again, or configure "
            "GEMINI_MODEL with an available Gemini model."
        ) from last_error
    raise last_error


def get_video_id(url):
    match = re.search(r"(?:v=|\/)([0-9A-Za-z_-]{11})(?:[?&#/].*)?$", url.strip())
    return match.group(1) if match else None


def get_video_transcript_with_gemini(video_url, retries=3):
    if client is None:
        raise ValueError(
            "GEMINI_API_KEY is not set. Set the environment variable GEMINI_API_KEY and restart the app."
        )

    contents = genai_types.Content(
        parts=[
            genai_types.Part(
                file_data=genai_types.FileData(file_uri=video_url)
            ),
            genai_types.Part(text=VIDEO_TRANSCRIPT_PROMPT),
        ]
    )
    for attempt in range(retries):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=contents,
            )
        except Exception as exc:
            error_text = str(exc).lower()
            if any(
                marker in error_text
                for marker in ("429", "resource_exhausted", "quota", "rate limit")
            ):
                raise ValueError(
                    "Gemini's quota or rate limit was reached while reading the video. "
                    "Try again after the limit resets; no study set was saved."
                ) from exc
            if isinstance(exc, (TimeoutError, requests.exceptions.Timeout)) or any(
                marker in error_text for marker in ("timeout", "timed out")
            ):
                raise ValueError(
                    "Gemini timed out while processing the video. Please try again; "
                    "no study set was saved."
                ) from exc
            if is_temporary_model_error(exc) and attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            if is_temporary_model_error(exc):
                raise ValueError(
                    "Gemini is temporarily unavailable while processing the video. "
                    "Please try again; no study set was saved."
                ) from exc
            if any(
                marker in error_text
                for marker in (
                    "unsupported",
                    "not supported",
                    "does not support",
                    "invalid argument",
                    "model not found",
                )
            ):
                raise ValueError(
                    "The configured GEMINI_MODEL could not process YouTube video input. "
                    "Use a Gemini 2.5 or later model for this fallback; the model setting "
                    "was not changed; no study set was saved."
                ) from exc
            raise ValueError(
                "Gemini could not process this YouTube video. Confirm that it is public "
                "and available, then try again; no study set was saved."
            ) from exc

        transcript = (getattr(response, "text", None) or "").strip()
        candidates = getattr(response, "candidates", None) or []
        finish_reason = (
            getattr(candidates[0], "finish_reason", None) if candidates else None
        )
        if finish_reason and "MAX_TOKENS" in str(finish_reason).upper():
            raise ValueError(
                "Gemini reached its output limit before extracting the video's spoken "
                "content completely. No study set was saved."
            )
        if (
            not transcript
            or re.search(r"\bVIDEO_CONTENT_UNAVAILABLE\b", transcript, re.IGNORECASE)
            or re.search(
                r"\b(?:cannot|can't|could not|couldn't|unable to)\s+"
                r"(?:access|view|read|transcribe)\b",
                transcript,
                re.IGNORECASE,
            )
        ):
            raise ValueError(
                "Gemini could not read spoken content from this public YouTube video. "
                "No study set was saved."
            )
        return transcript

    raise ValueError(
        "Gemini is temporarily unavailable while processing the video. "
        "Please try again; no study set was saved."
    )


def get_transcript_text(video_id):
    try:
        transcript = YouTubeTranscriptApi().fetch(
            video_id,
            languages=TRANSCRIPT_LANGUAGES,
            preserve_formatting=False,
        )
    except requests.exceptions.ConnectionError as exc:
        raise ValueError(
            "Could not connect to YouTube. Check the firewall, VPN/proxy, or network "
            "restrictions and try again."
        ) from exc
    except requests.exceptions.Timeout as exc:
        raise ValueError("The YouTube request timed out. Check your connection and try again.") from exc
    except requests.exceptions.RequestException as exc:
        raise ValueError(
            "A network problem prevented fetching the YouTube transcript. Check internet, "
            "firewall, or proxy settings."
        ) from exc
    except NoTranscriptFound:
        try:
            transcript = YouTubeTranscriptApi().list(video_id).find_transcript(
                TRANSCRIPT_LANGUAGES
            ).fetch(preserve_formatting=False)
        except NoTranscriptFound as exc:
            raise YouTubeTranscriptUnavailable(
                "No transcript is available for this video in English, Telugu, Hindi, or Tamil."
            ) from exc
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise ValueError(
                "Could not reach YouTube to fetch the transcript. Check your connection and try again."
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise ValueError(
                "A network problem prevented fetching the YouTube transcript."
            ) from exc
        except Exception as exc:
            error_text = str(exc).lower()
            if any(
                marker in error_text
                for marker in (
                    "youtube is blocking requests",
                    "requestblocked",
                    "ipblocked",
                    "cloud provider",
                )
            ):
                raise YouTubeTranscriptBlocked(
                    "YouTube is blocking transcript requests from this network. Try a "
                    "different network, turn off VPN/proxy, or wait before retrying."
                ) from exc
            raise
    except Exception as exc:
        error_text = str(exc).lower()
        if any(
            marker in error_text
            for marker in ("youtube is blocking requests", "requestblocked", "ipblocked", "cloud provider")
        ):
            raise YouTubeTranscriptBlocked(
                "YouTube is blocking transcript requests from this network. Try a different "
                "network, turn off VPN/proxy, or wait before retrying."
            ) from exc
        raise

    return " ".join(item.text for item in transcript)


def parse_json_response(text):
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        match = re.search(r"(\{.*\}|\[.*\])", text or "", re.S)
        if not match:
            raise ValueError("Gemini did not return valid JSON. Please try generating again.")
        value = json.loads(match.group(1))

    if isinstance(value, dict):
        value = value.get("questions")
    if not isinstance(value, list) or not value:
        raise ValueError("Gemini returned no quiz questions. Please try generating again.")

    questions = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Gemini returned an invalid quiz question.")
        question = str(item.get("question", "")).strip()
        options = item.get("options", [])
        correct_answer = str(item.get("correct_answer", "")).strip()
        if not question or not isinstance(options, list) or len(options) < 2:
            raise ValueError("Gemini returned a quiz question with missing options.")
        options = [str(option).strip() for option in options if str(option).strip()]
        if correct_answer not in options:
            raise ValueError("Gemini returned a correct answer that is not one of the options.")
        questions.append(
            {
                "question": question,
                "options": options,
                "correct_answer": correct_answer,
                "topic": str(item.get("topic", "General concepts")).strip()
                or "General concepts",
                "explanation": str(item.get("explanation", "")).strip(),
            }
        )
    return questions


def parse_video_urls(raw_urls):
    urls = [line.strip() for line in raw_urls.splitlines() if line.strip()]
    videos = []
    for url in urls:
        video_id = get_video_id(url)
        if not video_id:
            raise ValueError(f"Could not read a valid YouTube video ID from: {url}")
        videos.append({"url": url, "video_id": video_id})
    return videos


def find_duplicate_transcripts(transcripts):
    pairs = []
    omitted_indexes = set()
    for first_index, first in enumerate(transcripts):
        first_words = set(re.findall(r"\w+", first["text"].lower()))
        for second_index in range(first_index + 1, len(transcripts)):
            second = transcripts[second_index]
            second_words = set(re.findall(r"\w+", second["text"].lower()))
            if not first_words or not second_words:
                continue
            if first_words == second_words:
                similarity = 1.0
            else:
                similarity = len(first_words & second_words) / len(first_words | second_words)
            exact_match = re.sub(r"\W+", " ", first["text"].lower()).strip() == re.sub(
                r"\W+", " ", second["text"].lower()
            ).strip()
            if exact_match or (min(len(first_words), len(second_words)) >= 40 and similarity >= 0.85):
                omitted_indexes.add(second_index)
                pairs.append(
                    {
                        "first_source": first_index + 1,
                        "duplicate_source": second_index + 1,
                        "similarity": round(similarity * 100),
                    }
                )
    unique_transcripts = [
        transcript
        for index, transcript in enumerate(transcripts)
        if index not in omitted_indexes
    ]
    return pairs, unique_transcripts


def extract_document_text(upload):
    filename = secure_filename(upload.filename or "")
    if not filename:
        raise ValueError("Choose a PDF or Word document (.docx) to upload.")

    extension = os.path.splitext(filename)[1].lower()
    if extension not in {".pdf", ".docx"}:
        raise ValueError(
            f"{filename} is not supported. Upload PDF (.pdf) or Word (.docx) files."
        )

    file_bytes = upload.read()
    if not file_bytes:
        raise ValueError(f"{filename} is empty.")

    try:
        if extension == ".pdf":
            if not file_bytes.startswith(b"%PDF-"):
                raise ValueError("The file does not have a valid PDF signature.")
            from pypdf import PdfReader

            reader = PdfReader(BytesIO(file_bytes), strict=False)
            if reader.is_encrypted:
                raise ValueError("Password-protected PDFs are not supported.")
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        else:
            if not file_bytes.startswith(b"PK"):
                raise ValueError("The file does not have a valid DOCX signature.")
            document = Document(BytesIO(file_bytes))
            paragraphs = [paragraph.text for paragraph in document.paragraphs]
            table_rows = [
                " | ".join(cell.text for cell in row.cells)
                for table in document.tables
                for row in table.rows
            ]
            text = "\n".join(paragraphs + table_rows)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not read {filename}. Check that the file is a valid, uncorrupted document.") from exc

    text = text.strip()
    if not text:
        raise ValueError(
            f"No selectable text was found in {filename}. Scanned/image-only PDFs need OCR before upload."
        )
    return filename, text


def get_duplicate_source_numbers(duplicate_pairs):
    return {
        pair.get("duplicate_source", pair.get("duplicate_video"))
        for pair in duplicate_pairs
    }


@app.errorhandler(RequestEntityTooLarge)
def handle_upload_too_large(_error):
    flash("The total upload is too large. Keep all selected files under 32 MB.", "error")
    return redirect(url_for("index")), 413


def require_login(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        if not user_id or not store.get_user_by_id(user_id):
            session.clear()
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


@app.context_processor
def inject_template_values():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return {"csrf_token": session["_csrf_token"]}


@app.before_request
def validate_csrf_token():
    if request.method == "POST":
        expected = session.get("_csrf_token", "")
        submitted = request.form.get("csrf_token", "")
        if not expected or not hmac.compare_digest(expected, submitted):
            abort(400, description="Your form session expired. Reload the page and try again.")


def authenticated_redirect():
    return redirect(url_for("index"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return authenticated_redirect()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(username) > 80:
            flash("Username or email must be between 3 and 80 characters.", "error")
        elif len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        else:
            try:
                user_id = store.create_user(username, generate_password_hash(password))
            except store.IntegrityError:
                if store.get_user_by_username(username) is None:
                    raise
                flash("An account with that username or email already exists.", "error")
            else:
                session.clear()
                session["user_id"] = user_id
                flash("Account created. Your study data will be saved privately to this account.", "success")
                return authenticated_redirect()
    return render_template("auth.html", page_title="Create account", submit_label="Register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return authenticated_redirect()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = store.get_user_by_username(username)
        if not user or not check_password_hash(user["password_hash"], password):
            flash("Invalid username/email or password.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            flash(f"Welcome back, {user['username']}.", "success")
            return authenticated_redirect()
    return render_template("auth.html", page_title="Sign in", submit_label="Sign in")


@app.post("/logout")
@require_login
def logout():
    session.clear()
    flash("You have signed out.", "success")
    return redirect(url_for("login"))


def build_generation_prompt(response_type, language, difficulty, transcript_text):
    prompts = {
        "short": (
            "Summarize the following YouTube transcripts into a short, easy-to-understand "
            f"summary in {language}. Use bullet points."
        ),
        "detailed": (
            "Summarize the following YouTube transcripts in detail, covering key ideas and "
            f"examples in {language}. Use clear sections or bullet points."
        ),
        "questions": (
            "Create a list of useful interview questions based on the following YouTube "
            f"transcripts, in {language}."
        ),
        "quiz": (
            f"Create 5 multiple-choice quiz questions at {difficulty} difficulty based on the "
            f"following transcripts, in {language}. {QUIZ_DIFFICULTIES[difficulty]} "
            "Return valid JSON only as an array of objects with keys question, options, "
            "correct_answer, topic, and explanation. The correct_answer must exactly match "
            "one option. Use concise, specific topic names."
        ),
    }
    return f"{prompts[response_type]}\n\nTranscripts:\n{transcript_text}"


def submit_quiz(user_id):
    quiz_id = request.form.get("quiz_id", type=int)
    quiz = store.get_quiz(quiz_id, user_id) if quiz_id else None
    if quiz is None:
        raise ValueError("This quiz is no longer available. Open a saved study set and try again.")

    results = []
    score = 0
    for index, question in enumerate(quiz["questions"]):
        answer = request.form.get(f"quiz_answer_{index}", "").strip()
        if not answer:
            raise ValueError("Please answer every quiz question before submitting.")
        if answer not in question["options"]:
            raise ValueError("A submitted answer was not one of the quiz options.")
        correct = answer == question["correct_answer"]
        score += int(correct)
        results.append(
            {
                "question": question["question"],
                "your_answer": answer,
                "correct_answer": question["correct_answer"],
                "topic": question["topic"],
                "is_correct": correct,
                "explanation": question["explanation"],
            }
        )
    store.save_quiz_attempt(quiz_id, user_id, score, len(results), results)
    flash(f"Quiz submitted: {score} / {len(results)}.", "success")
    return redirect(url_for("index", study_id=quiz["study_set_id"]))


@app.route("/", methods=["GET", "POST"])
@require_login
def index():
    user_id = session["user_id"]
    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "submit_quiz":
            try:
                return submit_quiz(user_id)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("index"))

        raw_urls = request.form.get("video_urls", request.form.get("url", ""))
        uploaded_documents = [
            upload
            for upload in request.files.getlist("documents")
            if upload and upload.filename
        ]
        language = request.form.get("language", "English")
        response_type = request.form.get("response_type", "short")
        difficulty = request.form.get("difficulty_level", "Medium")
        if response_type not in {"short", "detailed", "questions", "quiz"}:
            flash("Choose a valid notes or quiz type.", "error")
            return redirect(url_for("index"))
        if difficulty not in QUIZ_DIFFICULTIES:
            difficulty = "Medium"

        try:
            if len(uploaded_documents) > MAX_DOCUMENTS_PER_REQUEST:
                raise ValueError(
                    f"Upload up to {MAX_DOCUMENTS_PER_REQUEST} documents at a time."
                )
            videos = parse_video_urls(raw_urls)
            if not videos and not uploaded_documents:
                raise ValueError("Add at least one YouTube link or upload a PDF/Word document.")

            transcripts = []
            transcript_cache = {}
            for index, video in enumerate(videos, start=1):
                if video["video_id"] not in transcript_cache:
                    try:
                        transcript_cache[video["video_id"]] = get_transcript_text(
                            video["video_id"]
                        )
                    except (
                        YouTubeTranscriptBlocked,
                        YouTubeTranscriptUnavailable,
                    ):
                        transcript_cache[video["video_id"]] = (
                            get_video_transcript_with_gemini(
                                f"https://www.youtube.com/watch?v={video['video_id']}"
                            )
                        )
                transcripts.append(
                    {
                        "source_type": "video",
                        "source_number": index,
                        "video_number": index,
                        "name": f"Video {index}",
                        "url": video["url"],
                        "video_id": video["video_id"],
                        "text": transcript_cache[video["video_id"]],
                    }
                )

            for upload in uploaded_documents:
                filename, text = extract_document_text(upload)
                source_number = len(transcripts) + 1
                transcripts.append(
                    {
                        "source_type": "document",
                        "source_number": source_number,
                        "name": filename,
                        "document_name": filename,
                        "url": "",
                        "video_id": "",
                        "text": text,
                    }
                )

            duplicate_pairs, unique_transcripts = find_duplicate_transcripts(transcripts)
            combined_transcript = "\n\n".join(
                f"{item['name']} content:\n{item['text']}"
                for item in unique_transcripts
            )
            prompt = build_generation_prompt(
                response_type, language, difficulty, combined_transcript
            )
            generated = generate_content_with_retry(prompt)
            if response_type == "quiz":
                questions = parse_json_response(generated.text)
                notes = "Quiz questions generated. Answer them below to see your score."
            else:
                questions = None
                notes = generated.text or ""

            source_labels = []
            if videos:
                source_labels.append(f"{len(videos)} video{'s' if len(videos) != 1 else ''}")
            if uploaded_documents:
                source_labels.append(
                    f"{len(uploaded_documents)} document"
                    f"{'s' if len(uploaded_documents) != 1 else ''}"
                )
            title = "Study set: " + " + ".join(source_labels)
            study_set_id = store.create_study_set(
                user_id,
                title,
                language,
                response_type,
                [video["url"] for video in videos],
                transcripts,
                duplicate_pairs,
                notes,
            )
            if questions:
                store.save_quiz(study_set_id, "quiz", difficulty, questions)
            flash("Study set saved to your account.", "success")
            return redirect(url_for("index", study_id=study_set_id))
        except Exception as exc:
            message = str(exc)
            if "not found" in message.lower() or "modelservice.listmodels" in message.lower():
                message = (
                    "Gemini model is unavailable. Check your API key and GEMINI_MODEL setting. "
                    f"{message}"
                )
            flash(message, "error")
            return redirect(url_for("index"))

    study_sets = store.list_study_sets(user_id)
    selected_id = request.args.get("study_id", type=int) or session.get("current_study_id")
    current_study = store.get_study_set(selected_id, user_id) if selected_id else None
    if selected_id and current_study is None:
        flash("That study set is not available in your account.", "error")
    if current_study:
        session["current_study_id"] = current_study["id"]
    quizzes = store.list_quizzes(current_study["id"], user_id) if current_study else []
    current_quiz = quizzes[0] if quizzes else None
    selected_quiz_id = request.args.get("quiz_id", type=int)
    if selected_quiz_id and current_study:
        selected_quiz = store.get_quiz(selected_quiz_id, user_id)
        if selected_quiz and selected_quiz["study_set_id"] == current_study["id"]:
            current_quiz = selected_quiz
    latest_attempt = (
        store.get_latest_quiz_attempt(current_quiz["id"], user_id)
        if current_quiz
        else None
    )
    if latest_attempt:
        latest_attempt["results"] = json.loads(latest_attempt["results_json"])

    weak_topics = (
        store.get_weak_topics(current_study["id"], user_id) if current_study else []
    )
    return render_template(
        "index.html",
        user=store.get_user_by_id(user_id),
        study_sets=study_sets,
        current_study=current_study,
        quizzes=quizzes,
        response_type=current_study["response_type"] if current_study else "short",
        selected_language=current_study["language"] if current_study else "English",
        selected_difficulty=(
            current_quiz["difficulty"]
            if current_quiz and current_quiz["difficulty"] in QUIZ_DIFFICULTIES
            else "Medium"
        ),
        quiz=current_quiz,
        quiz_results=latest_attempt["results"] if latest_attempt else [],
        quiz_score=f"{latest_attempt['score']} / {latest_attempt['total']}" if latest_attempt else None,
        quiz_attempts=store.get_quiz_attempt_history(current_study["id"], user_id) if current_study else [],
        weak_topics=weak_topics,
        study_plans=store.list_study_plans(current_study["id"], user_id) if current_study else [],
        tutor_messages=store.get_tutor_messages(current_study["id"], user_id) if current_study else [],
    )


@app.post("/study-plan")
@require_login
def create_study_plan():
    user_id = session["user_id"]
    study_set_id = request.form.get("study_id", type=int)
    study = store.get_study_set(study_set_id, user_id) if study_set_id else None
    if study is None:
        flash("Open a saved study set before creating a study plan.", "error")
        return redirect(url_for("index"))
    days = request.form.get("days", type=int)
    if days is None or not 1 <= days <= 90:
        flash("Choose a plan length from 1 to 90 days.", "error")
        return redirect(url_for("index", study_id=study_set_id))
    transcripts = [
        item["text"]
        for item in study["transcripts"]
        if item.get("source_number", item.get("video_number"))
        not in get_duplicate_source_numbers(study["duplicate_pairs"])
    ]
    weak_topics = store.get_weak_topics(study_set_id, user_id)
    weak_topic_names = ", ".join(topic["topic"] for topic in weak_topics) or "none identified yet"
    try:
        plan = generate_content_with_retry(
            f"Create a practical {days}-day study plan in {study['language']} using the "
            f"following video transcripts. Divide each day into a short learning goal, "
            f"review activity, and self-check. Prioritize these weak topics from quiz "
            f"performance: {weak_topic_names}. "
            f"Return clear day-by-day headings.\n\nTranscripts:\n{'\n\n'.join(transcripts)}"
        ).text
        store.save_study_plan(study_set_id, user_id, days, plan or "")
        flash("Study plan saved.", "success")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("index", study_id=study_set_id))


@app.post("/retest")
@require_login
def create_retest():
    user_id = session["user_id"]
    study_set_id = request.form.get("study_id", type=int)
    study = store.get_study_set(study_set_id, user_id) if study_set_id else None
    if study is None:
        flash("Open a saved study set before creating a retest.", "error")
        return redirect(url_for("index"))
    weak_topics = store.get_weak_topics(study_set_id, user_id)
    if not weak_topics:
        flash("No weak topics detected yet. Submit a quiz first.", "error")
        return redirect(url_for("index", study_id=study_set_id))

    excluded = get_duplicate_source_numbers(study["duplicate_pairs"])
    transcript_text = "\n\n".join(
        item["text"]
        for item in study["transcripts"]
        if item.get("source_number", item.get("video_number")) not in excluded
    )
    topics = ", ".join(item["topic"] for item in weak_topics)
    previous_questions = "\n".join(
        f"- {question['question']}"
        for previous_quiz in store.list_quizzes(study_set_id, user_id)
        for question in previous_quiz["questions"]
    )
    prompt = (
        f"Create 5 new multiple-choice questions in {study['language']} for a retest. "
        f"Focus only on these weak topics based on the learner's quiz history: {topics}. "
        f"Do not repeat or lightly reword these previous questions:\n{previous_questions}\n\n"
        "Return valid JSON only as an array with question, "
        "options, correct_answer, topic, and explanation. Ensure the answer exactly matches "
        "one option.\n\nSource transcripts:\n" + transcript_text
    )
    try:
        questions = parse_json_response(generate_content_with_retry(prompt).text)
        store.save_quiz(study_set_id, "retest", "Targeted", questions)
        flash(f"Retest generated for weak topics: {topics}.", "success")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("index", study_id=study_set_id))


@app.post("/tutor")
@require_login
def tutor():
    user_id = session["user_id"]
    study_set_id = request.form.get("study_id", type=int)
    study = store.get_study_set(study_set_id, user_id) if study_set_id else None
    question = request.form.get("message", "").strip()
    if study is None:
        flash("Open a saved study set before asking the tutor.", "error")
        return redirect(url_for("index"))
    if not question:
        flash("Type or dictate a question for the AI tutor.", "error")
        return redirect(url_for("index", study_id=study_set_id))
    if len(question) > 4000:
        flash("Tutor questions must be 4,000 characters or fewer.", "error")
        return redirect(url_for("index", study_id=study_set_id))

    store.save_tutor_message(study_set_id, user_id, "user", question)
    messages = store.get_tutor_messages(study_set_id, user_id, limit=12)
    history = "\n".join(
        f"{'Learner' if message['role'] == 'user' else 'Tutor'}: {message['content']}"
        for message in messages[:-1]
    )
    source_text = "\n\n".join(
        item["text"]
        for item in study["transcripts"]
        if item.get("source_number", item.get("video_number"))
        not in get_duplicate_source_numbers(study["duplicate_pairs"])
    )
    prompt = (
        f"You are a helpful AI tutor. Answer the learner using the study materials below. "
        f"If a fact is not covered there, say so clearly and then offer general help. "
        f"Respond in {study['language']} where practical.\n\n"
        f"Study materials:\n{source_text[:40000]}\n\n"
        f"Conversation so far:\n{history}\n\nLearner: {question}"
    )
    try:
        answer = generate_content_with_retry(prompt).text
        if not answer:
            raise ValueError("The tutor returned an empty answer. Please try again.")
        store.save_tutor_message(study_set_id, user_id, "assistant", answer)
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("index", study_id=study_set_id))


if __name__ == "__main__":
    app.run(debug=True)
