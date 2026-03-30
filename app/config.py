from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Vehicle Document Parser"
    database_url: str = "sqlite:///./vehicle_records.db"
    upload_max_size_mb: int = 20
    ocr_confidence_threshold: float = 0.5

    class Config:
        env_file = ".env"


settings = Settings()
