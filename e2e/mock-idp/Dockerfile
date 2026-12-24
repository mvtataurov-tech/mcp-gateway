# Mock IdP для E2E: JWKS + /oauth2/token (client_credentials и RFC 8693 exchange)
# + журнал обменов на /test/exchanges. Зависимости минимальны: pyjwt + cryptography.
FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir "pyjwt>=2.8,<3" "cryptography>=42"

COPY app.py ./

EXPOSE 8080

CMD ["python", "app.py"]
