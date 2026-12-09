from src.config import ADMIN
from src.db import Database


class UserService:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def is_admin(user_id: int) -> bool:
        return ADMIN > 0 and user_id == ADMIN

    def if_user_exist(self, user_id: int) -> bool:
        return self.db.get_user(user_id) is not None

    def add_new_user(self, user_id: int, username: str | None) -> bool:
        if self.if_user_exist(user_id):
            return False
        self.db.add_user(user_id, username)
        return True
