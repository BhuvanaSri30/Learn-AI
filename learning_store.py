import json
import os
import sqlite3
from contextlib import contextmanager


if os.environ.get("VERCEL"):
    DATABASE_PATH = os.environ.get("DATABASE_PATH", "/tmp/learning.db")
else:
    DATABASE_PATH = os.environ.get(
        "DATABASE_PATH",
        os.path.join(os.path.dirname(__file__), "instance", "learning.db")
    )



@contextmanager
def connect_database():
    os.makedirs(os.path.dirname(os.path.abspath(DATABASE_PATH)), exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database():
    with connect_database() as database:
        database.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS study_sets (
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
            );

            CREATE TABLE IF NOT EXISTS quizzes (
                id INTEGER PRIMARY KEY,
                study_set_id INTEGER NOT NULL REFERENCES study_sets(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                difficulty TEXT NOT NULL,
                questions_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS quiz_attempts (
                id INTEGER PRIMARY KEY,
                quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                score INTEGER NOT NULL,
                total INTEGER NOT NULL,
                results_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS study_plans (
                id INTEGER PRIMARY KEY,
                study_set_id INTEGER NOT NULL REFERENCES study_sets(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                days INTEGER NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS tutor_messages (
                id INTEGER PRIMARY KEY,
                study_set_id INTEGER NOT NULL REFERENCES study_sets(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS study_sets_user_created
                ON study_sets(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS quiz_attempts_user
                ON quiz_attempts(user_id, quiz_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS tutor_messages_user
                ON tutor_messages(user_id, study_set_id, id);
            """
        )


def create_user(username, password_hash):
    with connect_database() as database:
        cursor = database.execute(
            """
            INSERT INTO users (username, password_hash)
            VALUES (?, ?)
            """,
            (username, password_hash),
        )
        return cursor.lastrowid


def get_user_by_username(username):
    with connect_database() as database:
        row = database.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id):
    with connect_database() as database:
        row = database.execute(
            "SELECT id, username FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def create_study_set(user_id, title, language, response_type, urls, transcripts,
                     duplicate_pairs, notes):
    with connect_database() as database:
        cursor = database.execute(
            """
            INSERT INTO study_sets (
                user_id, title, language, response_type, urls_json,
                transcripts_json, duplicate_pairs_json, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                title,
                language,
                response_type,
                json.dumps(urls),
                json.dumps(transcripts),
                json.dumps(duplicate_pairs),
                notes,
            ),
        )
        return cursor.lastrowid


def get_study_set(study_set_id, user_id):
    with connect_database() as database:
        row = database.execute(
            "SELECT * FROM study_sets WHERE id = ? AND user_id = ?",
            (study_set_id, user_id),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["urls"] = json.loads(result.pop("urls_json"))
        result["transcripts"] = json.loads(result.pop("transcripts_json"))
        result["duplicate_pairs"] = json.loads(result.pop("duplicate_pairs_json"))
        return result


def list_study_sets(user_id):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT id, title, response_type, created_at
            FROM study_sets WHERE user_id = ?
            ORDER BY id DESC
            """,
            (user_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def save_quiz(study_set_id, kind, difficulty, questions):
    with connect_database() as database:
        cursor = database.execute(
            """
            INSERT INTO quizzes (study_set_id, kind, difficulty, questions_json)
            VALUES (?, ?, ?, ?)
            """,
            (study_set_id, kind, difficulty, json.dumps(questions)),
        )
        return cursor.lastrowid


def get_quiz(quiz_id, user_id):
    with connect_database() as database:
        row = database.execute(
            """
            SELECT q.* FROM quizzes q
            JOIN study_sets s ON s.id = q.study_set_id
            WHERE q.id = ? AND s.user_id = ?
            """,
            (quiz_id, user_id),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["questions"] = json.loads(result.pop("questions_json"))
        return result


def list_quizzes(study_set_id, user_id):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT q.* FROM quizzes q
            JOIN study_sets s ON s.id = q.study_set_id
            WHERE q.study_set_id = ? AND s.user_id = ?
            ORDER BY q.id DESC
            """,
            (study_set_id, user_id),
        ).fetchall()
        quizzes = []
        for row in rows:
            quiz = dict(row)
            quiz["questions"] = json.loads(quiz.pop("questions_json"))
            quizzes.append(quiz)
        return quizzes


def save_quiz_attempt(quiz_id, user_id, score, total, results):
    with connect_database() as database:
        database.execute(
            """
            INSERT INTO quiz_attempts (quiz_id, user_id, score, total, results_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (quiz_id, user_id, score, total, json.dumps(results)),
        )


def get_weak_topics(study_set_id, user_id):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT a.results_json
            FROM quiz_attempts a
            JOIN quizzes q ON q.id = a.quiz_id
            JOIN study_sets s ON s.id = q.study_set_id
            WHERE q.study_set_id = ? AND a.user_id = ? AND s.user_id = ?
            ORDER BY a.id DESC
            """,
            (study_set_id, user_id, user_id),
        ).fetchall()

    topic_stats = {}
    for row in rows:
        for result in json.loads(row["results_json"]):
            topic = result["topic"]
            stats = topic_stats.setdefault(topic, {"correct": 0, "total": 0})
            stats["total"] += 1
            stats["correct"] += int(result["is_correct"])

    return sorted(
        (
            {"topic": topic, "correct": stats["correct"], "total": stats["total"]}
            for topic, stats in topic_stats.items()
            if stats["correct"] / stats["total"] < 0.7
        ),
        key=lambda item: (item["correct"] / item["total"], item["topic"]),
    )


def get_latest_quiz_attempt(quiz_id, user_id):
    with connect_database() as database:
        row = database.execute(
            """
            SELECT a.*
            FROM quiz_attempts a
            JOIN quizzes q ON q.id = a.quiz_id
            JOIN study_sets s ON s.id = q.study_set_id
            WHERE q.id = ? AND a.user_id = ? AND s.user_id = ?
            ORDER BY a.id DESC LIMIT 1
            """,
            (quiz_id, user_id, user_id),
        ).fetchone()
        return dict(row) if row else None


def get_quiz_attempt_history(study_set_id, user_id):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT a.id, a.score, a.total, a.created_at, q.kind
            FROM quiz_attempts a
            JOIN quizzes q ON q.id = a.quiz_id
            JOIN study_sets s ON s.id = q.study_set_id
            WHERE q.study_set_id = ? AND a.user_id = ? AND s.user_id = ?
            ORDER BY a.id DESC
            """,
            (study_set_id, user_id, user_id),
        ).fetchall()
        return [dict(row) for row in rows]


def save_study_plan(study_set_id, user_id, days, content):
    with connect_database() as database:
        database.execute(
            """
            INSERT INTO study_plans (study_set_id, user_id, days, content)
            VALUES (?, ?, ?, ?)
            """,
            (study_set_id, user_id, days, content),
        )


def list_study_plans(study_set_id, user_id):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT p.* FROM study_plans p
            JOIN study_sets s ON s.id = p.study_set_id
            WHERE p.study_set_id = ? AND p.user_id = ? AND s.user_id = ?
            ORDER BY p.id DESC
            """,
            (study_set_id, user_id, user_id),
        ).fetchall()
        return [dict(row) for row in rows]


def save_tutor_message(study_set_id, user_id, role, content):
    with connect_database() as database:
        database.execute(
            """
            INSERT INTO tutor_messages (study_set_id, user_id, role, content)
            VALUES (?, ?, ?, ?)
            """,
            (study_set_id, user_id, role, content),
        )


def get_tutor_messages(study_set_id, user_id, limit=40):
    with connect_database() as database:
        rows = database.execute(
            """
            SELECT role, content, created_at FROM tutor_messages
            WHERE study_set_id = ? AND user_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (study_set_id, user_id, limit),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]


initialize_database()
