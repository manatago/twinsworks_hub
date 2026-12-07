# uriage（売上ダッシュボード）の閲覧専用コンテナ。
# コードと DB はイメージに入れず、Mac から同期される /uriage（読み取り専用）を使う。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    URIAGE_READONLY=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /uriage
EXPOSE 8501
# baseUrlPath を /uriage にして、Tailscale Serve の同じホスト名の下（/uriage）で出す。
# CORS/XSRF はプロキシ越しの Origin 不一致で WebSocket が弾かれるので切る
# （テールネット内のみ公開・閲覧専用でアップロードもない）。
# fileWatcherType=poll: 同期で src/ が更新されたら再読み込みする。
CMD ["streamlit", "run", "/uriage/src/app.py", \
     "--server.address=0.0.0.0", "--server.port=8501", \
     "--server.baseUrlPath=uriage", "--server.headless=true", \
     "--server.enableCORS=false", "--server.enableXsrfProtection=false", \
     "--server.fileWatcherType=poll", "--browser.gatherUsageStats=false"]
