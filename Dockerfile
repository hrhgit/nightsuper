FROM python:3.12-slim AS hidden-reader
RUN apt-get update && apt-get install -y --no-install-recommends cmake g++ make
ADD --checksum=sha256:4d78e6aa4a9124b58dff994416525294fbab2990fe905a640d4cbd26bf563a31 https://codeload.github.com/ggml-org/llama.cpp/tar.gz/a7a98e0fffed794396b3fbad4dcdbbc184963645 /tmp/llama.tar.gz
RUN mkdir /source && tar -xzf /tmp/llama.tar.gz -C /source --strip-components=1 && \
    cmake -S /source -B /build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
      -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DLLAMA_CURL=OFF && \
    cmake --build /build --target llama-cli llama-server --parallel 4

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.21 /uv /bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --locked
COPY --from=hidden-reader /build/bin/llama-cli /build/bin/llama-server /opt/hidden-reader/
ADD --checksum=sha256:6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/91cad51170dc346986eccefdc2dd33a9da36ead9/qwen2.5-1.5b-instruct-q4_k_m.gguf /opt/hidden-reader/model.gguf
COPY --from=hidden-reader /source/LICENSE /opt/hidden-reader/LICENSE.llama.cpp
ADD --checksum=sha256:832dd9e00a68dd83b3c3fb9f5588dad7dcf337a0db50f7d9483f310cd292e92e https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/91cad51170dc346986eccefdc2dd33a9da36ead9/LICENSE /opt/hidden-reader/LICENSE.Qwen
COPY src src
COPY config config
COPY scenarios scenarios
COPY tests tests
COPY containers containers
