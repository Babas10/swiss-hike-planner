# The web app on Red Hat UBI 9 with Python 3.12. Runs as any user id (OpenShift).
#   podman build -t hikerli-app .
FROM registry.access.redhat.com/ubi9/python-312:latest

COPY --chown=1001:0 pyproject.toml README.md LICENSE ./
COPY --chown=1001:0 src ./src
RUN pip install --no-cache-dir . && rm -rf src

# Cached API responses go to a writable directory (an emptyDir in the cluster).
ENV HIKE_DATA_DIR=/tmp/hike-data \
    PYTHONUNBUFFERED=1

USER 1001
EXPOSE 8080
CMD ["uvicorn", "hike_planner.web.app:app", "--host", "0.0.0.0", "--port", "8080", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
