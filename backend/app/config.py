from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field

class Settings(BaseSettings):
    APP_ENV: str = "development"
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    DATABASE_URL: str = Field(default="postgresql://postgres:postgrespassword@localhost:5432/anytimellm")
    PINECONE_API_KEY: str = Field(default="")
    PINECONE_INDEX_NAME: str = Field(default="anytimellm")
    GEMINI_API_KEY: str = Field(default="")
    OPENAI_API_KEY: str = Field(default="")
    
    # WhatsApp gateway (whatsapp-gateway/). The token is a shared secret; linking stays off while it is empty.
    WHATSAPP_GATEWAY_URL: str = Field(default="http://127.0.0.1:3100")
    WHATSAPP_GATEWAY_TOKEN: str = Field(default="")
    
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
    META_GRAPH_VERSION: str = "v27.0"
    META_SIGNUP_VERSION: str = "v4"
    RAZORPAY_WEBHOOK_SECRET: str = ""
    GOOGLE_CLIENT_ID: str = Field(default="")


    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()
