module.exports = {
  apps: [
    {
      name: "Heronesbot",
      script: "bot.py",
      interpreter: ".venv/Scripts/python.exe", // Windows; на Linux: ".venv/bin/python"
      autorestart: true,
    },
  ],
};
