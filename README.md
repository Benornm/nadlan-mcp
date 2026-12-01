# Nadlan MCP — שרת MCP מרוחק לנתוני נדל"ן ממשלתיים בישראל

שרת MCP (Streamable HTTP) קריאה-בלבד, מוגן OAuth 2.1, שמאפשר לנתח את שוק
הנדל"ן בישראל: מחירי דירות, השוואת שכונות, מגמות, שכירות ותשואות — ממקורות
ממשלתיים בלבד.

## כלים (10, כולם read-only)

| כלי | מקור | מה מחזיר |
|---|---|---|
| `search` | nadlan.gov.il / GovMap autocomplete | חיפוש חופשי בעברית → מזהים (יישוב/שכונה/רחוב/כתובת) |
| `get_settlement_overview` | nadlan.gov.il | חציון לפי חדרים, שינוי YoY, תשואת שכירות, ציון יוקרה ליישוב (`rent=true` לשכירות) |
| `get_neighborhood_overview` | nadlan.gov.il | אותם מדדים לשכונה |
| `list_neighborhoods` | nadlan.gov.il | שכונות של יישוב |
| `list_streets` | nadlan.gov.il | רחובות של יישוב, עם סינון עברי סובלני (גרש/סופיות) |
| `list_property_types` | nadlan.gov.il | קודי סוג נכס (101 = דירה בבית קומות…) |
| `get_street_deals` | **GovMap** | עסקאות פרטניות ברחוב: מחיר, תאריך, שטח, חדרים, קומה + חציון אחרי סינון חריגים |
| `get_neighborhood_deals` | **GovMap** | עסקאות פרטניות בשכונה |
| `find_recent_deals_for_address` | **GovMap** | עסקאות אחרונות ליד כתובת בעברית |
| `get_housing_price_index` | **למ"ס (CBS)** | מדד מחירי הדירות הרשמי, סדרה 40010 |

בכל תשובה יש שדה `source` והערות טריות/מגבלות.

### דוגמאות בעברית
- `search("רוטשילד תל אביב")` → מזהי רחוב/יישוב
- `get_settlement_overview(5000)` → תל אביב-יפו: חציון 3 חדרים, YoY, תשואה
- `find_recent_deals_for_address("דיזנגוף 100 תל אביב")` → עסקאות בסביבה
- `get_housing_price_index(12)` → 12 חודשי מדד אחרונים לאימות מגמה

## מגבלות שחייבים לדעת (אומתו חי, 2.12.2026)

1. **עסקאות פרטניות מ-nadlan.gov.il אינן זמינות אוטומטית** — ה-endpoint
   מוגן ב-reCAPTCHA Enterprise מאז סוף 2026. השרת הזה **לא** משחזר את חתימת
   ה-HMAC של האתר, **לא** כולל `signing.py`, ו**לא** עוקף CAPTCHA בשום צורה.
2. **גם ה-`/real-estate/*` של GovMap מוגנים כיום ב-reCAPTCHA** (מחזירים
   HTTP 403 עם `reCAPTCHA token is required`). כלי ה-GovMap בנויים ומוכנים,
   ובמצב הנוכחי מחזירים בכנות `gated: true` ורשימה ריקה. ה-autocomplete של
   GovMap פתוח ועובד.
3. **אין API רשמי מתועד** לאף אחד מהמקורות מלבד הלמ"ס. הנתיבים הם אותם
   endpoints שהאתרים עצמם משתמשים בהם — בלי SLA. ה-caching וה-rate limiting
   כאן הם חלק מהמוצר, לא תוספת.
4. מחירי עסקאות הם **מחירים מדווחים** לרשות המסים (כולל עסקאות משפחתיות/
   חלקיות) — לכן מוחזר חציון אחרי סינון חריגים, לא ממוצע בלבד.
5. מדד הלמ"ס: שלושת הערכים האחרונים **ארעיים** ומתעדכנים; המדד מפגר
   2–3 חודשים אחרי השוק.
6. חיפוש: ה-autocomplete הראשי הוא ה-search-service של GovMap
   ‏(`www.govmap.gov.il/api/search-service/autocomplete`, אותו endpoint
   שמשמש את `find_recent_deals_for_address`), והתוצאות מועשרות למזהי
   nadlan.gov.il (קוד יישוב / מזהה רחוב סטטי / UNIQ_ID של שכונה) כשההתאמה
   חד-משמעית. ה-autocomplete הישן (`es.govmap.gov.il`) חוסם חלק מכתובות
   ה-egress (מחזיר empty reply) ולכן משמש רק כגיבוי, ואחריו התאמת שמות
   יישובים מתוך אינדקס `setl_types` הסטטי.

## ארכיטקטורה

```
Muse (Custom Connector)
   │  OAuth 2.1: DCR → authorize (MCP_OWNER_SECRET) → code+PKCE S256 → JWT
   ▼
FastMCP (Streamable HTTP, stateless)  /mcp   +   /health (פתוח)
   ├─ nadlan/client.py   → data.nadlan.gov.il (JSON סטטי, cache 6h/24h)
   ├─ nadlan/govmap.py   → www.govmap.gov.il/api (deals, cache 1h)
   └─ nadlan/cbs.py      → api.cbs.gov.il/index (סדרה 40010, cache 1d)
```

- **OAuth**: `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource` (resource = כתובת השרת),
  `/register` (DCR, נשלט ב-`MCP_ALLOW_REGISTRATION`), `/authorize`, `/token`
  (‏PKCE S256 חובה, refresh עם rotation), `/revoke`. Access token = JWT
  חתום ב-`MCP_SECRET` (stateless). Clients/codes/refresh נשמרים ב-Upstash
  Redis אם הוגדר, אחרת בזיכרון (אזהרה בלוג). אפשר לשתף Upstash database
  קיים עם שרתים אחרים של הבעלים — כל המפתחות של שרת זה מבודדים תחת
  ה-prefix ‏`nadlan:` ‏(`nadlan:oauth:*`).
- **Redirect URI allowlist**: `https://agent.meta.ai/api/hatch/oauth/callback`
  ו-localhost בלבד.
- **Hardening**: rate limiting יוצא (nadlan ≤5/s, GovMap ≤4/s, CBS ≤2/s)
  ונכנס (120/min ל-`/mcp`, ‏30/min ל-`/token`); timeouts מפוצלים
  (connect 5s / read 20s); retry אחד עם backoff וכיבוד `Retry-After`;
  User-Agent מזוהה `NadlanMCP/1.0` — בלי התחזות לדפדפן ובלי
  Origin/Referer מזויפים; ולידציית מזהים מספריים; שגיאות נקיות בלי
  stack traces.
  יוצא דופן מתועד: ל-`es.govmap.gov.il` בלבד נעשה שימוש ב-TLS
  `SECLEVEL=1`, כי ה-cipher suite הישן של המארח נדחה ברמת האבטחה ברירת
  המחדל של Python. **אימות התעודה נשאר פעיל** — זו לא השבתת TLS.
- **עברית**: `ensure_ascii=False`, נרמול גרש/גרשיים וסופיות בסינון רחובות.

## הרצה מקומית

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # מלא ערכי dummy מקומיים בלבד
set -a; . ./.env; set +a
.venv/bin/python -m nadlan.mcp_server          # http://127.0.0.1:8000
.venv/bin/python -m pytest tests/ -q           # 13 טסטים אופליין
.venv/bin/python scripts/e2e_local.py http://127.0.0.1:8000 <owner-secret>
```

## פריסה (Render, חינמי)

`render.yaml` + `Dockerfile` מוכנים (Frankfurt, healthCheck `/health`).
משתני סביבה (כולם `sync: false`, ממלאים ב-Dashboard):
`MCP_SECRET`, `MCP_OWNER_SECRET`, `PUBLIC_BASE_URL`,
`UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`,
`MCP_ALLOW_REGISTRATION` (להעביר ל-`false` אחרי רישום הלקוח הראשון).
הגדר `PUBLIC_BASE_URL` **לפני** חיבור ה-Connector — ה-Host חייב להיות
ב-allowlist של ה-Transport Security, וה-resource של ה-OAuth נגזר ממנו.

## ייחוס (MIT)

- מבוסס על [Etelis/nadlan-mcp](https://github.com/Etelis/nadlan-mcp)
  (Itay Etelis, MIT) — עיצוב הלקוח לנתונים הסטטיים של nadlan.gov.il.
- שכבת העסקאות בעיצוב בהשראת
  [nitzpo/nadlan-mcp](https://github.com/nitzpo/nadlan-mcp) (MIT) —
  מימוש httpx מקורי נכתב לשרת זה.
- רישיון מלא בקובץ `LICENSE`.
