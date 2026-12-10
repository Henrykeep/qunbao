"""数据库快照恢复：先停服务，再  python restore.py [快照文件]（不带参数 = 列出快照）。
恢复前把当前库另存为 .before-restore，快照先过 quick_check，坏快照不会覆盖现有数据。"""
import os, shutil, sqlite3, sys

DB = os.environ.get("DB_PATH", "/data/qunbao.db")


def snapshots(db=DB):
    d = os.path.join(os.path.dirname(db) or ".", "backups")
    try:
        return [os.path.join(d, f) for f in sorted(os.listdir(d), reverse=True) if f.startswith("qunbao-") and f.endswith(".db")]
    except OSError:
        return []


def restore(snap, db=DB):
    c = sqlite3.connect(snap)
    try:
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("快照损坏，没有覆盖现有数据")
    finally:
        c.close()
    if os.path.exists(db):
        shutil.copy2(db, db + ".before-restore")
    for ext in ("-wal", "-shm"):  # 旧库残留的日志会和恢复出的库对不上
        if os.path.exists(db + ext):
            os.remove(db + ext)
    shutil.copy2(snap, db)
    return db + ".before-restore"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        for s in snapshots():
            print(s, round(os.path.getsize(s) / 1048576, 1), "MB")
        print("恢复：先停服务，再 python restore.py latest（最新一份）或 <上面的快照路径>")
    else:
        arg = sys.argv[1]
        if arg == "latest":
            ss = snapshots()
            if not ss:
                sys.exit("没有找到快照")
            arg = ss[0]
        print("已从", arg, "恢复，原库另存为", restore(arg))
