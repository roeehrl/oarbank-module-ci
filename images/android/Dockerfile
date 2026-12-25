# Android: JDK 17, the command-line SDK (platform-tools, a platform, build-tools, the NDK) and Rust for JNI crates.
ARG BASE=ghcr.io/roeehrl/oarbank-ci/rust:latest
FROM ${BASE}
ARG DEBIAN_FRONTEND=noninteractive
ARG CMDLINE_TOOLS=11076708
ARG PLATFORM=android-35
ARG BUILD_TOOLS=35.0.0
ARG NDK=27.2.12479018
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-17-jdk-headless \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s "$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")" /opt/java-17
ENV JAVA_HOME=/opt/java-17 ANDROID_HOME=/opt/android-sdk ANDROID_SDK_ROOT=/opt/android-sdk
ENV PATH=$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$PATH
# Google ships the NDK and aapt2 for x86-64 Linux only. On arm64 they run through Rosetta (or qemu), which needs the
# x86-64 system libraries.
RUN if [ "$(dpkg --print-architecture)" != amd64 ]; then dpkg --add-architecture amd64 && apt-get update \
    && apt-get install -y --no-install-recommends libc6:amd64 libstdc++6:amd64 zlib1g:amd64 \
    && rm -rf /var/lib/apt/lists/*; fi
RUN mkdir -p "$ANDROID_HOME/cmdline-tools" \
    && curl -sSfL -o /tmp/tools.zip "https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS}_latest.zip" \
    && unzip -q /tmp/tools.zip -d /tmp/tools && mv /tmp/tools/cmdline-tools "$ANDROID_HOME/cmdline-tools/latest" \
    && rm -rf /tmp/tools /tmp/tools.zip \
    && yes | sdkmanager --licenses >/dev/null \
    && sdkmanager --install "platform-tools" "platforms;${PLATFORM}" "build-tools;${BUILD_TOOLS}" "ndk;${NDK}" >/dev/null \
    && rustup target add aarch64-linux-android armv7-linux-androideabi x86_64-linux-android \
    && chmod -R a+w "$ANDROID_HOME"
ENV ANDROID_NDK_HOME=$ANDROID_HOME/ndk/$NDK
