# Serverless Orders

מערכת Serverless לניהול הזמנות לעסקים קטנים. פרויקט גמר בקורס AWS.

| תיקייה או קובץ | מה יש בו |
|---|---|
| `backend/` | הקוד של שש פונקציות ה-Lambda |
| `web/` | האתר: HTML, CSS ו-JavaScript |
| `deploy.py` | מקים או מעדכן את כל המערכת בחשבון AWS. מתאים לחשבון הראשי ולחשבון הגיבוי |
| `scripts/check_stages_1_5.py` | בודק את שלבים 1-5 כפי שנבנו בקונסול, לפני ההרצה הראשונה של `deploy.py` |

## פריסה

ב-AWS CloudShell, באזור us-east-1:

```
python3 deploy.py
```

בסוף מודפסות ההגדרות לאתר. מעתיקים אותן ל-`web/config.js`, תחת `main` או `backup`. אתר הגיבוי נפתח עם `?env=backup` בסוף הכתובת.
