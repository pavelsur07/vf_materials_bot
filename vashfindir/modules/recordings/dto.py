from pydantic import BaseModel, ConfigDict


class DiscoveryResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Сколько встреч с записями вернул Zoom за период
    recordings: int
    # id пользователей Zoom, запрос записей по которым завершился ошибкой
    failed_users: list[str]
