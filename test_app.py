import json
from io import BytesIO
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
import learning_store as store
from docx import Document


REPEATED_TRANSCRIPT = " ".join(
    ["biology cell structure membrane nucleus mitochondria energy process function study concept"] * 12
)
OTHER_TRANSCRIPT = " ".join(
    ["chemistry atoms molecules reaction bonding electron transfer laboratory experiment"] * 12
)
QUESTIONS = [
    {
        "question": f"Question {index}",
        "options": ["Right", "Wrong"],
        "correct_answer": "Right",
        "topic": "Cell structure",
        "explanation": "Review the cell structure concept.",
    }
    for index in range(1, 6)
]


def create_text_pdf(text):
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n"
        + stream
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(pdf)


class LearningFeaturesTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.previous_database_path = store.DATABASE_PATH
        self.previous_database_url = store.DATABASE_URL
        self.previous_integrity_error = store.IntegrityError
        store.DATABASE_URL = ""
        store.IntegrityError = sqlite3.IntegrityError
        store.DATABASE_PATH = str(Path(self.temp_directory.name) / "learning.sqlite3")
        store.initialize_database()
        app.app.config.update(TESTING=True, SECRET_KEY="test-session-key")
        self.client = app.app.test_client()
        self._register(self.client, "learner@example.test")

        def fetch_transcript(video_id):
            if video_id in {"dQw4w9WgXcQ", "abcdefghijk"}:
                return REPEATED_TRANSCRIPT
            return OTHER_TRANSCRIPT

        self.generated_prompts = []

        def generate(prompt):
            self.generated_prompts.append(prompt)
            if "Return valid JSON only" in prompt or "Create 5 new multiple-choice" in prompt:
                return SimpleNamespace(text=json.dumps(QUESTIONS))
            if "Create a practical" in prompt:
                return SimpleNamespace(text="Day 1: Review the key ideas.")
            return SimpleNamespace(text="A cell membrane controls what enters and leaves a cell.")

        self.transcript_patch = patch.object(app, "get_transcript_text", side_effect=fetch_transcript)
        self.generate_patch = patch.object(app, "generate_content_with_retry", side_effect=generate)
        self.transcript_patch.start()
        self.generate_patch.start()

    def tearDown(self):
        self.generate_patch.stop()
        self.transcript_patch.stop()
        store.DATABASE_PATH = self.previous_database_path
        store.DATABASE_URL = self.previous_database_url
        store.IntegrityError = self.previous_integrity_error
        self.temp_directory.cleanup()

    @staticmethod
    def _csrf(response):
        match = re.search(
            r'name="csrf_token" value="([^"]+)"',
            response.get_data(as_text=True),
        )
        if not match:
            raise AssertionError("The rendered page did not include a CSRF token.")
        return match.group(1)

    def _register(self, client, username):
        response = client.get("/register")
        response = client.post(
            "/register",
            data={
                "csrf_token": self._csrf(response),
                "username": username,
                "password": "password123",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Create a study set", html)
        self.assertNotIn("recovery code", html.lower())
        return response

    def _generate_quiz(self, difficulty, urls=None):
        page = self.client.get("/")
        response = self.client.post(
            "/",
            data={
                "csrf_token": self._csrf(page),
                "action": "generate",
                "video_urls": urls
                or "https://youtube.com/watch?v=dQw4w9WgXcQ\nhttps://youtu.be/abcdefghijk\nhttps://youtu.be/zyxwvutsrqp",
                "language": "English",
                "response_type": "quiz",
                "difficulty_level": difficulty,
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        return response

    def _generate_short(self, video_url, response_type="short", difficulty="Medium"):
        page = self.client.get("/")
        response = self.client.post(
            "/",
            data={
                "csrf_token": self._csrf(page),
                "action": "generate",
                "video_urls": video_url,
                "language": "English",
                "response_type": response_type,
                "difficulty_level": difficulty,
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        return response

    def test_blocked_or_missing_transcript_uses_gemini_and_persists_source_text(self):
        video_url = "https://youtu.be/dQw4w9WgXcQ"
        gemini_video_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        failures = (
            app.YouTubeTranscriptBlocked("YouTube blocked transcript requests."),
            app.YouTubeTranscriptUnavailable("No captions are available."),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with patch.object(app, "get_transcript_text", side_effect=failure):
                    with patch.object(
                        app,
                        "get_video_transcript_with_gemini",
                        return_value=REPEATED_TRANSCRIPT,
                    ) as gemini_fallback:
                        response = self._generate_short(video_url)

                html = response.get_data(as_text=True)
                self.assertIn("A cell membrane controls", html)
                gemini_fallback.assert_called_once_with(gemini_video_url)
                study_id = int(
                    re.search(r"/\?study_id=(\d+)", html).group(1)
                )
                study = store.get_study_set(study_id, 1)
                self.assertEqual(study["transcripts"][0]["text"], REPEATED_TRANSCRIPT)
                self.assertEqual(
                    self.generated_prompts[-1],
                    app.build_generation_prompt(
                        "short",
                        "English",
                        "Medium",
                        f"Video 1 content:\n{REPEATED_TRANSCRIPT}",
                    ),
                )
                study_page = self.client.get("/")
                plan_response = self.client.post(
                    "/study-plan",
                    data={
                        "csrf_token": self._csrf(study_page),
                        "study_id": str(study_id),
                        "days": "3",
                    },
                    follow_redirects=True,
                )
                self.assertIn("Day 1: Review the key ideas.", plan_response.get_data(as_text=True))
                self.assertIn(REPEATED_TRANSCRIPT, self.generated_prompts[-1])

                tutor_response = self.client.post(
                    "/tutor",
                    data={
                        "csrf_token": self._csrf(plan_response),
                        "study_id": str(study_id),
                        "message": "Explain the source.",
                    },
                    follow_redirects=True,
                )
                self.assertIn("controls what enters", tutor_response.get_data(as_text=True))
                self.assertIn(REPEATED_TRANSCRIPT, self.generated_prompts[-1])

    def test_gemini_video_transcript_uses_configured_model_and_public_url(self):
        video_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        generation = SimpleNamespace(
            generate_content=Mock(
                return_value=SimpleNamespace(text=REPEATED_TRANSCRIPT)
            )
        )
        with patch.object(app, "client", SimpleNamespace(models=generation)):
            transcript = app.get_video_transcript_with_gemini(video_url)

        self.assertEqual(transcript, REPEATED_TRANSCRIPT)
        generation.generate_content.assert_called_once()
        call = generation.generate_content.call_args.kwargs
        self.assertEqual(call["model"], app.MODEL_NAME)
        parts = call["contents"].parts
        self.assertEqual(parts[0].file_data.file_uri, video_url)
        self.assertIn("actual video content", parts[1].text)
        self.assertIn("VIDEO_CONTENT_UNAVAILABLE", parts[1].text)

    def test_gemini_video_fallback_rejects_unavailable_or_incomplete_responses(self):
        invalid_responses = (
            SimpleNamespace(text="VIDEO_CONTENT_UNAVAILABLE"),
            SimpleNamespace(text=""),
            SimpleNamespace(
                text="truncated",
                candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
            ),
        )
        for response in invalid_responses:
            with self.subTest(response=response):
                generation = SimpleNamespace(
                    generate_content=Mock(return_value=response)
                )
                with patch.object(app, "client", SimpleNamespace(models=generation)):
                    with self.assertRaisesRegex(ValueError, "No study set was saved"):
                        app.get_video_transcript_with_gemini(
                            "https://youtu.be/dQw4w9WgXcQ"
                        )

    def test_gemini_video_fallback_reports_quota_timeout_and_model_errors(self):
        failures = (
            (RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded"), "quota or rate limit"),
            (TimeoutError("request timed out"), "timed out"),
            (RuntimeError("model does not support video input"), "GEMINI_MODEL"),
            (RuntimeError("503 Service Unavailable"), "temporarily unavailable"),
        )
        for failure, expected_message in failures:
            with self.subTest(failure=str(failure)):
                generation = SimpleNamespace(
                    generate_content=Mock(side_effect=failure)
                )
                with patch.object(app.time, "sleep"):
                    with patch.object(app, "client", SimpleNamespace(models=generation)):
                        with self.assertRaisesRegex(ValueError, expected_message):
                            app.get_video_transcript_with_gemini(
                                "https://youtu.be/dQw4w9WgXcQ"
                            )
                if "503" in str(failure):
                    self.assertEqual(generation.generate_content.call_count, 3)

    def test_gemini_fallback_failure_does_not_save_a_study_set(self):
        video_url = "https://youtu.be/dQw4w9WgXcQ"
        before = store.list_study_sets(1)
        with patch.object(
            app,
            "get_transcript_text",
            side_effect=app.YouTubeTranscriptBlocked("YouTube blocked requests."),
        ):
            with patch.object(
                app,
                "get_video_transcript_with_gemini",
                side_effect=ValueError("Gemini quota limit reached."),
            ):
                response = self._generate_short(video_url)

        self.assertIn("Gemini quota limit reached.", response.get_data(as_text=True))
        self.assertEqual(store.list_study_sets(1), before)

    def test_fallback_transcripts_keep_quiz_format_and_difficulty(self):
        video_url = "https://youtu.be/dQw4w9WgXcQ"
        with patch.object(
            app,
            "get_transcript_text",
            side_effect=app.YouTubeTranscriptBlocked("YouTube blocked requests."),
        ):
            with patch.object(
                app,
                "get_video_transcript_with_gemini",
                return_value=REPEATED_TRANSCRIPT,
            ):
                response = self._generate_short(
                    video_url, response_type="quiz", difficulty="Hard"
                )

        html = response.get_data(as_text=True)
        self.assertIn("Question 1", html)
        self.assertIn('value="Hard" checked', html)
        study_id = int(re.search(r"/\?study_id=(\d+)", html).group(1))
        quizzes = store.list_quizzes(study_id, 1)
        self.assertEqual(quizzes[0]["difficulty"], "Hard")
        self.assertEqual(len(quizzes[0]["questions"]), 5)

    def test_duplicate_detection_uses_gemini_fallback_transcripts(self):
        first_url = "https://youtu.be/dQw4w9WgXcQ"
        second_url = "https://youtu.be/abcdefghijk"
        blocked_errors = [
            app.YouTubeTranscriptBlocked("YouTube blocked requests."),
            app.YouTubeTranscriptBlocked("YouTube blocked requests."),
        ]
        with patch.object(
            app, "get_transcript_text", side_effect=blocked_errors
        ):
            with patch.object(
                app,
                "get_video_transcript_with_gemini",
                return_value=REPEATED_TRANSCRIPT,
            ) as fallback:
                response = self._generate_short(f"{first_url}\n{second_url}")

        html = response.get_data(as_text=True)
        self.assertIn("Repeated content detected.", html)
        study_id = int(re.search(r"/\?study_id=(\d+)", html).group(1))
        study = store.get_study_set(study_id, 1)
        self.assertEqual(study["duplicate_pairs"][0]["duplicate_source"], 2)
        self.assertEqual(fallback.call_count, 2)
        self.assertEqual(
            fallback.call_args_list[0].args[0],
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertEqual(
            fallback.call_args_list[1].args[0],
            "https://www.youtube.com/watch?v=abcdefghijk",
        )

    def test_unrelated_transcript_error_does_not_use_gemini_fallback(self):
        before = store.list_study_sets(1)
        with patch.object(
            app,
            "get_transcript_text",
            side_effect=ValueError("The YouTube request timed out."),
        ):
            with patch.object(app, "get_video_transcript_with_gemini") as fallback:
                response = self._generate_short("https://youtu.be/dQw4w9WgXcQ")

        fallback.assert_not_called()
        self.assertIn("The YouTube request timed out.", response.get_data(as_text=True))
        self.assertEqual(store.list_study_sets(1), before)

    def test_multiple_videos_quiz_overlap_scoring_and_targeted_retest(self):
        response = self._generate_quiz("Medium")
        html = response.get_data(as_text=True)
        self.assertIn("Repeated content detected.", html)
        self.assertIn("Source 2 overlaps with Source 1", html)
        self.assertIn(REPEATED_TRANSCRIPT, self.generated_prompts[0])
        self.assertIn(OTHER_TRANSCRIPT, self.generated_prompts[0])
        self.assertEqual(self.generated_prompts[0].count(REPEATED_TRANSCRIPT), 1)
        self.assertIn("value=\"quiz\" selected", html)
        self.assertIn("value=\"Medium\" checked", html)
        self.assertIn("https://youtube.com/watch?v=dQw4w9WgXcQ", html)

        study_id = int(re.search(r"/\?study_id=(\d+)", html).group(1))
        quiz_id = int(re.search(r'name="quiz_id" value="(\d+)"', html).group(1))
        response = self.client.post(
            "/",
            data={
                "csrf_token": self._csrf(response),
                "action": "submit_quiz",
                "study_id": str(study_id),
                "quiz_id": str(quiz_id),
                **{f"quiz_answer_{index}": "Wrong" for index in range(5)},
            },
            follow_redirects=True,
        )
        self.assertIn("Your score: 0 / 5", response.get_data(as_text=True))
        self.assertIn("Cell structure", response.get_data(as_text=True))

        response = self.client.post(
            "/retest",
            data={
                "csrf_token": self._csrf(response),
                "study_id": str(study_id),
            },
            follow_redirects=True,
        )
        self.assertIn("Targeted retest", response.get_data(as_text=True))
        self.assertIn("Cell structure", self.generated_prompts[-1])
        self.assertIn("Question 1", self.generated_prompts[-1])

    def test_study_plan_tutor_and_repeat_generation_at_same_difficulty(self):
        response = self._generate_quiz("Hard", "https://youtu.be/dQw4w9WgXcQ")
        html = response.get_data(as_text=True)
        self.assertIn("value=\"Hard\" checked", html)
        study_id = int(re.search(r"/\?study_id=(\d+)", html).group(1))

        response = self.client.post(
            "/study-plan",
            data={
                "csrf_token": self._csrf(response),
                "study_id": str(study_id),
                "days": "4",
            },
            follow_redirects=True,
        )
        self.assertIn("Day 1: Review the key ideas.", response.get_data(as_text=True))

        response = self.client.post(
            "/tutor",
            data={
                "csrf_token": self._csrf(response),
                "study_id": str(study_id),
                "message": "What does the membrane do?",
            },
            follow_redirects=True,
        )
        self.assertIn("controls what enters and leaves", response.get_data(as_text=True))
        self.assertEqual(
            [message["role"] for message in store.get_tutor_messages(study_id, 1)],
            ["user", "assistant"],
        )

        changed_level_quiz = self._generate_quiz("Medium", "https://youtu.be/dQw4w9WgXcQ")
        self.assertIn("value=\"Medium\" checked", changed_level_quiz.get_data(as_text=True))
        repeated_level_quiz = self._generate_quiz("Medium", "https://youtu.be/dQw4w9WgXcQ")
        self.assertIn("value=\"Medium\" checked", repeated_level_quiz.get_data(as_text=True))
        self.assertEqual(len(store.list_study_sets(1)), 3)

    def test_existing_summary_generation_and_account_isolation(self):
        page = self.client.get("/")
        response = self.client.post(
            "/",
            data={
                "csrf_token": self._csrf(page),
                "action": "generate",
                "video_urls": "https://youtu.be/dQw4w9WgXcQ",
                "language": "English",
                "response_type": "short",
                "difficulty_level": "Medium",
            },
            follow_redirects=True,
        )
        self.assertIn("A cell membrane controls", response.get_data(as_text=True))
        study_id = int(
            re.search(r"/\?study_id=(\d+)", response.get_data(as_text=True)).group(1)
        )

        other_client = app.app.test_client()
        self._register(other_client, "another@example.test")
        other_page = other_client.get(f"/?study_id={study_id}", follow_redirects=True)
        self.assertNotIn("A cell membrane controls", other_page.get_data(as_text=True))
        self.assertEqual(store.list_study_sets(2), [])

    def test_login_logout_and_password_hashing(self):
        user = store.get_user_by_username("learner@example.test")
        self.assertNotEqual(user["password_hash"], "password123")

        response = self.client.post(
            "/logout",
            data={"csrf_token": self._csrf(self.client.get("/"))},
            follow_redirects=True,
        )
        self.assertIn("Sign in", response.get_data(as_text=True))
        store.initialize_database()
        login_page = self.client.get("/login")
        self.assertNotIn("Forgot Password?", login_page.get_data(as_text=True))
        self.assertEqual(self.client.get("/forgot-password").status_code, 404)
        self.assertEqual(self.client.get("/reset-password").status_code, 404)
        self.assertEqual(self.client.get("/account/recovery-code").status_code, 404)
        response = self.client.post(
            "/login",
            data={
                "csrf_token": self._csrf(login_page),
                "username": "LEARNER@EXAMPLE.TEST",
                "password": "password123",
            },
            follow_redirects=True,
        )
        self.assertIn("Create a study set", response.get_data(as_text=True))

    def test_registration_rejects_case_insensitive_duplicate_username(self):
        client = app.app.test_client()
        page = client.get("/register")
        response = client.post(
            "/register",
            data={
                "csrf_token": self._csrf(page),
                "username": "LEARNER@EXAMPLE.TEST",
                "password": "another-password",
            },
        )
        self.assertIn(
            "An account with that username or email already exists.",
            response.get_data(as_text=True),
        )
        self.assertEqual(len(store.list_study_sets(1)), 0)

    def test_postgres_sql_placeholder_adapter(self):
        class FakeConnection:
            def execute(self, query, parameters):
                self.query = query
                self.parameters = parameters
                return "cursor"

        connection = FakeConnection()
        database = store.DatabaseConnection(connection, postgres=True)
        cursor = database.execute(
            "SELECT id FROM users WHERE username = ? AND id = ?",
            ("learner@example.test", 1),
        )
        self.assertEqual(cursor, "cursor")
        self.assertEqual(
            connection.query,
            "SELECT id FROM users WHERE username = %s AND id = %s",
        )
        self.assertEqual(connection.parameters, ("learner@example.test", 1))

    def test_postgres_schema_uses_identity_keys_and_neon_safe_types(self):
        class FakeConnection:
            def __init__(self):
                self.queries = []

            def execute(self, query, parameters=()):
                self.queries.append(query)

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        connection = FakeConnection()
        fake_driver = SimpleNamespace(connect=lambda *args, **kwargs: connection)
        with patch.object(store, "DATABASE_URL", "postgresql://test.invalid/db"):
            with patch.object(store, "psycopg", fake_driver, create=True):
                with patch.object(store, "dict_row", object(), create=True):
                    store.initialize_database()

        schema = "\n".join(connection.queries)
        self.assertIn("BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", schema)
        self.assertIn("TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP", schema)
        self.assertIn("ON users(LOWER(username))", schema)
        self.assertNotIn("PRAGMA", schema)

    def test_production_without_database_url_fails_instead_of_using_sqlite(self):
        for marker in ("RENDER", "VERCEL"):
            with self.subTest(platform=marker):
                environment = os.environ.copy()
                environment.pop("DATABASE_URL", None)
                environment[marker] = "true"
                result = subprocess.run(
                    [sys.executable, "-c", "import learning_store"],
                    cwd=str(Path(__file__).parent),
                    env=environment,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "DATABASE_URL must be configured in production", result.stderr
                )

    def test_identical_non_english_transcripts_are_detected(self):
        transcript = "తెలుగు పాఠం శక్తి కణం జీవ శాస్త్రం " * 20
        pairs, unique = app.find_duplicate_transcripts(
            [
                {"video_number": 1, "text": transcript},
                {"video_number": 2, "text": transcript},
            ]
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(len(unique), 1)

    def test_pdf_and_docx_uploads_can_generate_and_save_study_material(self):
        document = Document()
        document.add_paragraph("Word document source: photosynthesis and chlorophyll.")
        docx_content = BytesIO()
        document.save(docx_content)
        docx_content.seek(0)

        page = self.client.get("/")
        response = self.client.post(
            "/",
            data={
                "csrf_token": self._csrf(page),
                "action": "generate",
                "video_urls": "",
                "language": "English",
                "response_type": "short",
                "documents": [
                    (BytesIO(create_text_pdf("PDF document source: cell division.")), "biology.pdf"),
                    (docx_content, "biology-notes.docx"),
                ],
            },
            follow_redirects=True,
        )
        html = response.get_data(as_text=True)
        self.assertIn("Study set: 2 documents", html)
        self.assertIn("biology.pdf", html)
        self.assertIn("biology-notes.docx", html)
        self.assertIn("PDF document source: cell division.", self.generated_prompts[-1])
        self.assertIn("Word document source: photosynthesis and chlorophyll.", self.generated_prompts[-1])

    def test_rejects_unsupported_and_unreadable_documents(self):
        with self.assertRaisesRegex(ValueError, "not supported"):
            app.extract_document_text(
                SimpleNamespace(filename="notes.doc", read=lambda: b"legacy word")
            )
        with self.assertRaisesRegex(ValueError, "valid PDF signature"):
            app.extract_document_text(
                SimpleNamespace(filename="notes.pdf", read=lambda: b"not a pdf")
            )

    def test_existing_user_schema_migrates_without_changing_user_data(self):
        original_path = store.DATABASE_PATH
        legacy_path = str(Path(self.temp_directory.name) / "legacy.sqlite3")
        store.DATABASE_PATH = legacy_path
        database = sqlite3.connect(legacy_path)
        try:
            database.execute(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    recovery_code_hash TEXT,
                    recovery_attempts INTEGER NOT NULL DEFAULT 0,
                    recovery_locked_until TEXT,
                    password_reset_token_hash TEXT,
                    password_reset_expires_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            database.execute(
                """
                CREATE TABLE study_sets (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    language TEXT NOT NULL,
                    response_type TEXT NOT NULL,
                    urls_json TEXT NOT NULL,
                    transcripts_json TEXT NOT NULL,
                    duplicate_pairs_json TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            database.execute(
                """
                INSERT INTO users (
                    username, password_hash, recovery_code_hash,
                    recovery_attempts, password_reset_token_hash
                ) VALUES (?, ?, ?, ?, ?)
                """,
                ("existing@example.test", "existing-password-hash", "legacy-hash", 2, "legacy-token"),
            )
            database.execute(
                """
                INSERT INTO study_sets (
                    user_id, title, language, response_type, urls_json,
                    transcripts_json, duplicate_pairs_json, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (1, "Saved set", "English", "short", "[]", "[]", "[]", "Saved notes"),
            )
            database.commit()
            store.initialize_database()
            existing_user = store.get_user_by_username("existing@example.test")
            self.assertEqual(existing_user["password_hash"], "existing-password-hash")
            self.assertEqual(store.get_study_set(1, 1)["notes"], "Saved notes")
            recovery_data = database.execute(
                """
                SELECT recovery_code_hash, recovery_attempts, password_reset_token_hash
                FROM users WHERE id = 1
                """
            ).fetchone()
            self.assertEqual(recovery_data, ("legacy-hash", 2, "legacy-token"))
        finally:
            database.close()
            store.DATABASE_PATH = original_path


if __name__ == "__main__":
    unittest.main()
