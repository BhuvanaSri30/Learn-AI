# LearnAI — AI-Powered Personalized Learning Assistant

LearnAI is a web-based study assistant that turns YouTube videos and uploaded documents into personalized learning materials. It uses Google's Gemini API to generate notes, quizzes, interview questions, study plans, and AI tutor responses from the user's selected content.

**GitHub:** https://github.com/BhuvanaSri30/Learn-AI  
**Live demo:** https://learn-ai-307e.onrender.com/ *(availability may depend on hosting status)*

## Key Features

- **YouTube-based learning:** Process one or more YouTube video links to create study material.
- **Document-based learning:** Extract text from PDF and DOCX documents for study material generation.
- **AI notes:** Generate short summaries or detailed, structured notes.
- **Interview preparation:** Generate interview questions based on the learning sources.
- **Interactive quizzes:** Generate multiple-choice questions at Easy, Medium, or Hard difficulty; review scores and explanations.
- **Personalized revision:** Identify weak topics from quiz attempts and generate targeted retests.
- **Study plans:** Create day-by-day plans that take weak topics into account.
- **AI tutor:** Ask follow-up questions grounded in the saved study material.
- **User accounts and history:** Register, sign in, and revisit saved study sets and quiz attempts.
- **Multilingual support:** Select the language used to generate the study material.
- **Transcript fallback:** Attempt Gemini-based video transcription when regular YouTube transcript retrieval is unavailable.

## Technology Stack

| Layer | Technologies |
| --- | --- |
| Frontend | HTML, CSS, JavaScript, Flask templates |
| Backend | Python, Flask |
| AI | Google Gemini API (`google-genai`) |
| Video text | YouTube Transcript API with Gemini fallback |
| Document processing | `pypdf`, `python-docx` |
| Database | PostgreSQL (production) / SQLite (local development) |
| Deployment | Gunicorn, Render |

## How It Works

1. Sign in or create an account.
2. Add one or more YouTube URLs or upload PDF/DOCX documents.
3. Choose the output language and content type.
4. LearnAI extracts source text and requests AI-generated study material.
5. Save your study set, attempt quizzes, review weak topics, create a study plan, or ask the AI tutor questions.

## Project Structure

```text
Learn-AI/
├── app.py              # Flask application and AI workflows
├── learning_store.py   # Database models, queries, and persistence
├── templates/          # HTML templates
├── static/             # CSS, JavaScript, and static assets
├── test_app.py         # Automated application tests
├── requirements.txt    # Python dependencies
└── .gitignore          # Excludes local secrets and temporary data
```

## Run Locally

Prerequisite: Python 3 and a Google Gemini API key.

```bash
git clone https://github.com/BhuvanaSri30/Learn-AI.git
cd Learn-AI
python -m venv .venv
```

Activate the virtual environment:

**Windows PowerShell**

```powershell
.venv\Scripts\Activate.ps1
```

**macOS / Linux**

```bash
source .venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Create a local `.env` file in the repository root with your **own** values:

```dotenv
GEMINI_API_KEY=your_gemini_api_key
FLASK_SECRET_KEY=your_long_random_flask_secret
# Optional for PostgreSQL; otherwise the app uses local SQLite:
# DATABASE_URL=postgresql://user:password@host:5432/database
# Optional Gemini model override:
# GEMINI_MODEL=models/gemini-2.5-flash
```

Start the development server:

```bash
python app.py
```

Open `http://127.0.0.1:5000` in your browser.

> Never commit `.env`, API keys, production database credentials, or user data. In production, configure environment variables in your hosting provider and run using a production server such as Gunicorn, not Flask's debug server.

## Tests

The repository includes unit tests for application behavior, including authentication, transcript fallback, generated content, and document handling.

```bash
python -m unittest test_app.py
```

## Current Limitations

- AI outputs may be inaccurate and should be reviewed before use.
- Some videos may be unavailable due to transcript, access, model, or quota restrictions.
- Demo availability depends on the hosting service and external APIs.

## Author

**BhuvanaSri Munagapati**  
B.Tech — Artificial Intelligence & Machine Learning  
GitHub: https://github.com/BhuvanaSri30
