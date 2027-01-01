from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field

class Settings(BaseSettings):
    APP_ENV: str = "development"
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    DB_POOL_SIZE: int = Field(default=6, ge=1, le=100)
    DB_MAX_OVERFLOW: int = Field(default=2, ge=0, le=100)
    DB_POOL_TIMEOUT: float = Field(default=3, gt=0, le=30)
    WHATSAPP_WORKERS: int = Field(default=3, ge=1, le=12)
    DATABASE_URL: str = Field(default="postgresql://postgres:postgrespassword@localhost:5432/anytimellm")
    PINECONE_API_KEY: str = Field(default="")
    PINECONE_INDEX_NAME: str = Field(default="anytimellm")
    GEMINI_API_KEY: str = Field(default="")
    OPENAI_API_KEY: str = Field(default="")
    
    
    # Google Cloud Vision Config
    GOOGLE_VISION_API_KEY: str = Field(default="")
    GOOGLE_APPLICATION_CREDENTIALS: str = Field(default="")
    GOOGLE_SERVICE_ACCOUNT_JSON: str = Field(default="")
    
    PORT: int = 8000
    HOST: str = "0.0.0.0"
    
    # JWT Auth Config
    JWT_SECRET_KEY: str = Field(default="anytimellm_secret_key_change_me_in_production")
    JWT_ALGORITHM: str = Field(default="HS256")
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=1440)
    META_COEXISTENCE_ENABLED: bool = False
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""
    META_CONFIG_ID: str = ""
    META_WEBHOOK_VERIFY_TOKEN: str = ""
    META_TOKEN_KEY: str = ""
    META_STAGING_WABA_ID: str = ""
    META_STAGING_PHONE_ID: str = ""
    META_STAGING_BUSINESS_ID: str = ""
    META_GRAPH_VERSION: str = "v27.0"
    META_SIGNUP_VERSION: str = "v4"
    PAYU_ENABLED: bool = False
    PAYU_LIVE_PUBLIC: bool = False
    PAYU_CHECK_OWNER_ID: str = ""
    PAYU_ENV: str = "test"
    PAYU_KEY: str = ""
    PAYU_SALT: str = ""
    PAYU_API_ORIGIN: str = ""
    PAYU_WEB_ORIGIN: str = ""
    GOOGLE_CLIENT_ID: str = Field(default="")
    ORDER_VAPID_PRIVATE: str = ""
    ORDER_VAPID_PUBLIC: str = ""
    ORDER_VAPID_CONTACT: str = ""
    ORDER_SMTP_HOST: str = ""
    ORDER_SMTP_PORT: int = 587
    ORDER_SMTP_USER: str = ""
    ORDER_SMTP_PASSWORD: str = ""
    ORDER_SMTP_FROM: str = ""
    ORDER_EMAIL_RECIPIENTS: str = ""


    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()
