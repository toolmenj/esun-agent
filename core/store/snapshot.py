"""Point-in-time 資料快照與 hash。重放的基礎：同一個 snapshot_hash 必須重現同一份 D-Plan
"""

def write_snapshot(date, payload):
    raise NotImplementedError

def load_snapshot(date):
    raise NotImplementedError

def snapshot_hash(date):
    raise NotImplementedError

