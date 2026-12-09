from src.owner import is_owner_user
from src.db import Database


class UserService:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def is_admin(user_id: int, username: str | None = None) -> bool:
        class _UserRef:
            def __init__(self, uid, uname):
                self.id = uid
                self.username = uname
        return is_owner_user(_UserRef(user_id, username))

    def if_user_exist(self, user_id: int) -> bool:
        return self.db.get_user(user_id) is not None

    def add_new_user(self, user_id: int, username: str | None) -> bool:
        if self.if_user_exist(user_id):
            return False
        self.db.add_user(user_id, username)
        return True
