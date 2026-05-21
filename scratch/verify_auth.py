from web.auth import hash_password, check_password

def test_auth():
    test_pass = "TestPassword123!"
    hashed = hash_password(test_pass)
    print(f"Hashed: {hashed}")
    
    verified = check_password(test_pass, hashed)
    print(f"Verified (same pass): {verified}")
    
    verified_wrong = check_password("WrongPassword", hashed)
    print(f"Verified (wrong pass): {verified_wrong}")

if __name__ == '__main__':
    test_auth()
