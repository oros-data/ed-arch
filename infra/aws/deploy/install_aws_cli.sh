#!/bin/sh
set -eu
: "${AWS_CLI_VERSION:?set AWS_CLI_VERSION to the exact AWS CLI v2 version to install}"
: "${AWS_CLI_SHA256:?set AWS_CLI_SHA256 to the sha256 of awscli-exe-linux-x86_64-\$AWS_CLI_VERSION.zip}"
: "${RUNNER_TEMP:?set RUNNER_TEMP to a directory the CLI may be unpacked and installed into}"
: "${GITHUB_PATH:?set GITHUB_PATH to the file the runner reads added PATH entries from}"
curl -fsSL -o "$RUNNER_TEMP/awscliv2.zip" "https://awscli.amazonaws.com/awscli-exe-linux-x86_64-$AWS_CLI_VERSION.zip"
echo "$AWS_CLI_SHA256  $RUNNER_TEMP/awscliv2.zip" | sha256sum --check
unzip -q -o "$RUNNER_TEMP/awscliv2.zip" -d "$RUNNER_TEMP/awscli"
"$RUNNER_TEMP/awscli/aws/install" --update --install-dir "$RUNNER_TEMP/aws-cli" --bin-dir "$RUNNER_TEMP/aws-bin"
echo "$RUNNER_TEMP/aws-bin" >> "$GITHUB_PATH"
