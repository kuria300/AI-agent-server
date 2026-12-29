import secrets
from .config import settings
from fastapi import Request, HTTPException, status

async def verify_api_key(request: Request):
    """
    Protects application endpoints by checking if the incoming request contains
    the correct API key inside its headers, while safely allowing browser
    OPTIONS preflight requests to bypass security checks.
    """

    if request.method == "OPTIONS":
        return

    x_api_key = request.headers.get("x-api-key")

  
    if not x_api_key or not secrets.compare_digest(x_api_key.encode(), settings.api_key.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, 
            detail="Invalid API key"
        )
