# Telegram-бот для запису на послуги

Демо-бот для салону, майстра, репетитора чи клініки: клієнти самі записуються на вільний час, власник одразу отримує сповіщення.

Спробувати: [@demobookingforubot](https://t.me/demobookingforubot)

## Що вміє

**Клієнт**
- обирає послугу → день → вільний час (зайнятий час і вихідні не показуються);
- залишає ім'я та телефон (кнопкою «Надіслати мій номер» або текстом);
- бачить свої записи й може скасувати;
- отримує нагадування за 2 години до візиту.

**Власник**
- миттєві сповіщення про нові записи й скасування (ім'я, телефон, нік);
- розклад на сьогодні й на тиждень;
- скасування запису однією кнопкою — клієнт отримує повідомлення.

Послуги, ціни, робочі години, вихідні й тривалість запису налаштовуються на початку файлу. Записи зберігаються в SQLite; захист від подвійного запису на той самий час.

## Запуск

```
pip install -r requirements.txt
python booking_bot.py
```

Перший запуск створить `config.txt` — впишіть туди токен від @BotFather і секретне слово власника. Щоб отримувати сповіщення, надішліть боту `/admin <слово>`.

---

**English:** Telegram booking bot (python-telegram-bot, SQLite): clients pick a service, day and free time slot, leave name and phone, get a reminder 2 hours before; the owner gets instant notifications, sees today's and weekly schedule and can cancel bookings. Services, prices, working hours and days off are configurable.
