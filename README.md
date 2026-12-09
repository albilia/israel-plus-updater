# עדכון אוטומטי של ערוצי ישראל

GitHub מריץ את `update_playlist.py` כל 3 שעות, בחינם, בלי שהמחשב צריך להיות דלוק. בכל הרצה הסקריפט:

1. מוריד את `israel plus.m3u` מהדרופבוקס.
2. בודק כל ערוץ בקטגוריה "עידן פלוס | ישראל": הכתובות שמוגדרות ב־`channels.json`, הכתובת הנוכחית ורשימת iptv-org.
3. בוחר כתובת שבאמת מנגנת, עדיף ב־1080p (FHD).
4. בונה קובץ EPG (לוח שידורים) רק לערוצים הישראליים. הוא מושך משלושה מקורות (epgshare01, ‏open-epg ו־iptv-epg.org), ולכל ערוץ לוקח את המקור הראשון שיש בו נתונים. את הקובץ הוא מפרסם בכתובת קבועה:
   `https://raw.githubusercontent.com/albilia/israel-plus-updater/epg/epg.xml.gz`
   הכתובת הזו כתובה בראש הפלייליסט. גם אם מקור מתחלף, הכתובת ומזהי הערוצים לא משתנים, ולכן אין צורך לשנות כלום בנגן.
5. מעלה את הקובץ בחזרה לדרופבוקס, ורק אם משהו השתנה. הקישור לקובץ נשאר אותו קישור.

שאר הקטגוריות לא משתנות. אם אף כתובת לא מגיבה, הערוץ נשאר כמו שהוא. אם אחד מחמשת הערוצים הראשיים נופל ואין לו תחליף, ההרצה מסומנת כנכשלת ו־GitHub שולח מייל.

## הגדרה חד־פעמית (כ־10 דקות)

### א. אפליקציית Dropbox
1. נכנסים ל־https://www.dropbox.com/developers/apps ובוחרים **Create app**.
2. בוחרים **Scoped access** ו־**Full Dropbox**, ונותנים שם כלשהו.
3. בלשונית **Permissions** מסמנים `files.content.read` ו־`files.content.write`, ולוחצים **Submit**.
4. בלשונית **Settings** מעתיקים את ה־**App key** וה־**App secret**.
5. במחשב מריצים: `python get_dropbox_token.py`. מדביקים את המפתחות, מאשרים בדפדפן ומדביקים את הקוד. הסקריפט מדפיס `DROPBOX_REFRESH_TOKEN`.

### ב. GitHub
1. פותחים חשבון ב־https://github.com (אם אין) ויוצרים מאגר חדש **Private**.
2. מעלים אליו את הקבצים מהתיקייה הזו (בלי קובץ ה־m3u): `update_playlist.py`, `channels.json` ותיקיית `.github`.
3. ב־**Settings → Secrets and variables → Actions → New repository secret** מוסיפים שלושה סודות:
   - `DROPBOX_APP_KEY`
   - `DROPBOX_APP_SECRET`
   - `DROPBOX_REFRESH_TOKEN`
4. בלשונית **Actions** בוחרים **עדכון רשימת ערוצים** ולוחצים **Run workflow** להרצה ראשונה. התוצאה מופיעה בסיכום ההרצה.

מכאן הכל רץ לבד.

## שינויים בעתיד
- **הוספת ערוץ או מקור:** עורכים את `channels.json` (`streams` מסודרים לפי עדיפות, `epg` הם מזהים אפשריים בלוח השידורים).
- **קובץ במיקום אחר בדרופבוקס:** מגדירים משתנה `DROPBOX_PATH` (ב־Variables), למשל `/IPTV/israel plus.m3u`.
- **אם GitHub חסום לשידורים הישראליים** (בסיכום ההרצה יופיע "nothing reachable"): אפשר להוסיף סוד `HTTPS_PROXY` עם פרוקסי ישראלי.
