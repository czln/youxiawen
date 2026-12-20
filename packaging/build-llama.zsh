#!/bin/zsh
# Run from the source archive pinned by fetch_deps.py.
set -euo pipefail
deps=${0:A:h:h}/build/deps
src="$deps/llama.cpp-171527522610996f5f0acf12334e185156ca8f44"
out="$deps/llama-build"
export MACOSX_DEPLOYMENT_TARGET=14.0
export SDKROOT="$(xcrun --sdk macosx --show-sdk-path)"
# Keep __FILE__ diagnostics independent of the developer's directory.
flags="-ffile-prefix-map=\"${src}\"=llama.cpp -ffile-prefix-map=\"${out}\"=build"
cmake -S "$src" -B "$out" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=14.0 -DCMAKE_OSX_ARCHITECTURES=arm64 \
  -DCMAKE_C_FLAGS="$flags" -DCMAKE_CXX_FLAGS="$flags" \
  -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DGGML_METAL=ON \
  -DGGML_METAL_EMBED_LIBRARY=ON -DGGML_CCACHE=OFF -DLLAMA_BUILD_SERVER=ON \
  -DLLAMA_BUILD_APP=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF \
  -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
  -DLLAMA_BUILD_IS_DEV=OFF -DLLAMA_BUILD_COMMIT=17152752 -DLLAMA_BUILD_NUMBER=110
cmake --build "$out" --target llama-server -j "${JOBS:-6}"
otool -L "$out/bin/llama-server"
vtool -show-build "$out/bin/llama-server"
