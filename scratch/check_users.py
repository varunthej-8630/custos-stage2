import sqlite3

def check_users():
    conn = sqlite3.connect('data/custos.db')
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute("SELECT id, username, role, password_hash FROM users")
        users = cursor.fetchall()
        print(f"Total users in DB: {len(users)}")
        for u in users:
            print(f"ID: {u['id']} | Username: {u['username']} | Role: {u['role']} | Hash: {u['password_hash'][:40]}...")
    except Exception as e:
        print(f"Error reading users: {e}")
    finally:
        conn.close()

if __name__ == '__main__':
    check_users()
