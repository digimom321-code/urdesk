class Blocked(Exception):
    def __init__(self, status: int, marker: str = ""):
        super().__init__(f"blocked {status} {marker}")
        self.status = status
        self.marker = marker

class Exhausted(Exception):
    pass

class BudgetExceeded(Exception):
    pass

class Deferred(Exception):
    pass
