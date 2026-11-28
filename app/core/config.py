from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # AI — no default; app will fail at startup if key is missing
    groq_api_key: str
    # Second chat model: free Gemma 4 via OpenRouter
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemma-4-31b-it:free"
    # Sarvam AI chat (api-subscription-key auth)
    sarvam_api_key: str = ""
    sarvam_model: str = "sarvam-105b-conversations"
    # Third chat model: MedGemma via a local Ollama server (not available on small hosts)
    ollama_base_url: str = "http://localhost:11434"
    ollama_medgemma_model: str = "medgemma:4b"
    chroma_persist_dir: str = "./data/chroma"
    # False on small hosts: skips the torch embedding model, so document search (Nori, uploads, AI insights) is unavailable.
    enable_local_embeddings: bool = True

    # DB
    sqlite_db_path: str = "./data/careview.db"

    # Firebase
    firebase_project_id: str = ""
    google_application_credentials: str = ""

    # App
    app_base_url: str = "http://localhost:3000"   # console URL for invite links

    # Demo auth — ONLY enable in non-production environments
    allow_demo_auth: bool = False
    # Shared password required alongside demo tokens (X-Access-Key header). Set it on any public deployment.
    access_password: str = ""

    # Email (Resend)
    resend_api_key: str = ""
    resend_from_email: str = "noreply@careview.app"

    # WhatsApp (Twilio)
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_from: str = "whatsapp:+14155238886"

    # Fitbit OAuth — register at dev.fitbit.com
    fitbit_client_id: str = ""
    fitbit_client_secret: str = ""
    fitbit_redirect_uri: str = "http://localhost:8000/api/v1/fitbit/callback"

    # Google Health OAuth — from Google Cloud Console
    google_health_client_id: str = ""
    google_health_client_secret: str = ""
    google_health_redirect_uri: str = "http://localhost:8000/api/v1/google-health/callback"

    # Super-admin seed email — default empty; must be set explicitly via env
    admin_seed_email: str = ""


settings = Settings()
