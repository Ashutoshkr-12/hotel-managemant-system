import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()
key = os.getenv("HOTEL_API_KEY", "")

print("Python:", sys.version.split()[0])
print("Requests:", requests.__version__)
if key and key != "put_your_key_here":
    print("API key: found")
else:
    print("API key: MISSING, check your .env file")