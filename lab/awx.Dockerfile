FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN pip install --no-cache-dir ansible-core==2.20.12 PyYAML==6.0.4 defusedxml==0.7.1
ENV PYTHONPATH=/project/packages/inventory:/project
WORKDIR /project
CMD ["python", "-m", "lab.awx_links"]
