#!/bin/sh
# 把 vtrans 装成全局命令：~/ .local/bin/vtrans
#
# 生成的启动器会先 cd 回项目根再调用项目 venv 里的 python -m vtrans，
# 这样 .env / work/ / state.db 始终落在项目里，从任何目录调用都不会
# 在别处生成 work、state.db。
#
# 用法：./install_cli.sh
set -eu

# 本脚本就放在项目根目录，dirname 即为项目路径
PROJECT="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
TARGET="${BIN_DIR}/vtrans"

mkdir -p "$BIN_DIR"

cat > "$TARGET" <<EOF
#!/bin/sh
# 由 tools/install_cli.sh 生成，重新安装会覆盖本文件。
set -e

PROJECT="${PROJECT}"

if [ ! -d "\$PROJECT" ]; then
  echo "vtrans: 项目目录不存在：\$PROJECT" >&2
  exit 1
fi

cd "\$PROJECT"

if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python -m vtrans "\$@"
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "vtrans: 缺少 .venv 且找不到 uv，请在项目目录执行 uv sync" >&2
  exit 1
fi

exec uv run --quiet vtrans "\$@"
EOF

chmod +x "$TARGET"
echo "已安装：$TARGET"
echo "项目路径：$PROJECT"

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *) echo "注意：${BIN_DIR} 不在 PATH 中，需要加进 shell 配置" ;;
esac
