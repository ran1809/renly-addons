# Renly Add-ons

## Renly Agent

אפליקציה ל-Home Assistant שקוראת דוחות מ-CashOnTab (קריאה בלבד) ומעבירה אותם לסוכן של רנלי.

### התקנה
1. Home Assistant ← הגדרות ← אפליקציות (Add-ons) ← חנות ← ⋮ ← מאגרים.
2. מוסיפים: `https://github.com/ran1809/renly-addons`
3. מתקינים את **Renly Agent**.
4. בלשונית **Configuration** ממלאים שם משתמש וסיסמה של CashOnTab ושומרים.
5. **Start**, ומסמנים Start on boot.

הסיסמה נשמרת רק בהגדרות האפליקציה על המחשב של Home Assistant.
היא לא נשלחת לשום מקום חוץ מטופס ההתחברות של CashOnTab.

### איך הסוכן משתמש בה
- לפי לוח זמנים (א'-ו'): בוקר, צהריים וערב.
- לפי בקשה: השירות `hassio.addon_stdin` עם `{"job": "evening"}` וכדומה.
- התוצאות נכתבות לחיישנים `sensor.renly_*` ב-Home Assistant.

### בטיחות
האפליקציה חוסמת לחיצות על כפתורים כמו שמור / מחק / אישור / הוסף. היא רק קוראת.
