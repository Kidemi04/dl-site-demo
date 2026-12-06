#!/usr/bin/env bash
# Deploy the remote Lambda transcoding function (run locally after `aws login` and `python build_layer.py`).
# 用法：bash deploy.sh            （可选：MEMORY=3008 / ARCH=x86_64 / STACK=dl-site-transcode-x86 bash deploy.sh）
# 会做：生成共享密钥（只写文件，不打印）→ 存进 SSM SecureString → 打包上传 → 部署 → 打印 Function URL
set -euo pipefail
cd "$(dirname "$0")"

REGION="${REGION:-ap-southeast-1}"
STACK="${STACK:-dl-site-transcode}"
PARAM="${PARAM:-/dl-site/transcode-secret}"
MEMORY="${MEMORY:-10240}"
ARCH="${ARCH:-arm64}"
export AWS_REGION="$REGION"

# 选好架构对应的 ffmpeg 包（旧版 build_layer.py 产出的 layer.zip 就是 arm64）
if [ -f "layer-$ARCH.zip" ]; then cp "layer-$ARCH.zip" layer.zip
elif [ "$ARCH" != arm64 ] || [ ! -f layer.zip ]; then echo "缺 layer-$ARCH.zip：先运行 python3 build_layer.py $ARCH"; exit 1; fi
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "账号 $ACCOUNT · 区域 $REGION · 栈 $STACK · 内存 ${MEMORY}MB · 架构 $ARCH"

# 1) 共享密钥：只写到 .transcode_secret（gitignore），之后传到服务器
if [ ! -s .transcode_secret ]; then
  "$(command -v python3 || command -v python)" -c "import secrets; print(secrets.token_hex(32), end='')" > .transcode_secret
  chmod 600 .transcode_secret 2>/dev/null || true
  echo "已生成新密钥 .transcode_secret"
fi
aws ssm put-parameter --name "$PARAM" --type SecureString --overwrite \
  --value "file://.transcode_secret" --query Version --output text >/dev/null
echo "密钥已写入 SSM：$PARAM"

# 2) 打包用的私有桶（只放模板和代码包）
ART="dl-site-cfn-artifacts-$ACCOUNT-$REGION"
if ! aws s3api head-bucket --bucket "$ART" 2>/dev/null; then
  aws s3api create-bucket --bucket "$ART" --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
  aws s3api put-public-access-block --bucket "$ART" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  echo "已创建打包桶 $ART"
fi

# 3) 打包 + 部署
aws cloudformation package --template-file template.yaml --s3-bucket "$ART" \
  --s3-prefix "$STACK" --output-template-file packaged.yaml >/dev/null
aws cloudformation deploy --template-file packaged.yaml --stack-name "$STACK" \
  --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
  --parameter-overrides SecretParamName="$PARAM" MemorySize="$MEMORY" Arch="$ARCH"

URL=$(aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='FunctionUrl'].OutputValue" --output text)
echo
echo "Function URL：$URL"
echo "下一步：把 .transcode_secret 传到服务器，并把这个 URL 填进 DL_TRANSCODE_URL（见 README「转码」一节）"
