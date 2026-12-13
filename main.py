name: Orihost-Renew

on:
  schedule:
    - cron: "23 4 * * *"
  workflow_dispatch:

jobs:
  renew:
    runs-on: ubuntu-latest

    steps:
      - name: 📥 拉取当前仓库代码
        uses: actions/checkout@v4

      - name: 🐍 设置 Python 并安装依赖
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: 📦 安装系统依赖与 Python 包
        run: |
          sudo apt-get update -y
          sudo apt-get install -y xvfb
          pip install --no-cache-dir seleniumbase requests

      - name: 🌐 安装 sing-box
        run: |
          curl -fsSL https://sing-box.app/install.sh | sh

      - name: 🚀 执行续期
        env:
          ORI_COOKIE: ${{ secrets.ORI_COOKIE }}
          HY2_URI: ${{ secrets.HY2_URI }}
          TG_BOT: ${{ secrets.TG_BOT }}
        run: python main.py

      - name: 📸 上传调试截图（仅失败时）
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: debug-screenshots
          path: debug_*.png
          if-no-files-found: ignore
