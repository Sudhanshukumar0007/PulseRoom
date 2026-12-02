from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    APP_ENV:str = 'development'
    DEBUG:bool = False
    APP_NAME:str = 'PulseRoom'
    VERSION:str = "0.1.0"

    DATABASE_URL :str
    REDIS_URL:str

    SECRET_KEY:str
    ALGORITHM:str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES:int = 15
    REFRESH_TOKEN_EXPIRE_TIME:int = 7

    # Per app instance. Keep instances * (pool + overflow) under Postgres max_connections.
    DB_POOL_SIZE:int = 10
    DB_MAX_OVERFLOW:int = 10
    REDIS_MAX_CONNECTIONS:int = 100

    model_config = SettingsConfigDict(
        env_file = '.env',
        env_file_encoding='utf-8',
        case_sensitive = True,
    )
settings = Settings()
