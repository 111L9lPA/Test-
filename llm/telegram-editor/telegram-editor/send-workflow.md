# Отправка, пересылка и лимиты

## Запрос
В чате Dot: «Сделай из этого статью для Telegram и пришли в „Личного“». Приложи текст, заголовки и разрешённые ссылки. Владелец пересылает готовое сообщение сам. Для исследования без запроса на отправку бот не вызывается.

## Рецепт
1. Сначала собираем простой макет: заголовок, короткое вступление, самостоятельные разделы с понятными названиями и подписанные ссылки. Текст и значения атрибутов экранируем перед вставкой в HTML. Ссылки проверяем отдельно; для примеров предпочтительны публичные HTTPS-ссылки.
2. Собираем **HTML для InputRichMessage**, а не обычного `sendMessage`. Для деталей используем `<details><summary>…</summary>…</details>`. Не добавляем `open`, если разделы должны быть закрыты при открытии сообщения.
3. Вызываем **`sendRichMessage`** с `rich_message.html` и `protect_content: false`. Токен берётся из существующей защищённой конфигурации локально, не печатается и в GitHub не попадает. Перед отправкой сверяем бота через `getMe`, а адрес назначения берём из подтверждённой привязки владельца. Никаких рестартов, новых команд или прав для бота для этой проверки не потребовалось.
4. Проверяем, что Telegram вернул ID сообщения, правильного бота и личный чат, а в `result.rich_message.blocks` есть блоки типа `details`. Отдельно проверяем пересылку в клиенте Telegram. Если ответ сервера потерялся, сначала выясняем, появилось ли сообщение, и не отправляем дубль вслепую.

Минимальное тело запроса (ID фиктивный, адрес ссылки демонстрационный):

```json
{
  "chat_id": 123456789,
  "protect_content": false,
  "rich_message": {
    "html": "<h1>Два помощника</h1><p>Выбери раздел.</p><details><summary><b>⚓ Морской бот</b></summary><p>Вопросы по инструкции.</p><p><a href=\"https://example.com/guide\">Открыть инструкцию</a></p></details>"
  }
}
```

Документация: [sendRichMessage](https://core.telegram.org/bots/api#sendrichmessage), [InputRichMessage](https://core.telegram.org/bots/api#inputrichmessage), [RichBlockDetails](https://core.telegram.org/bots/api#richblockdetails).

## Выбор формата и ограничения
- [InputRichMessage](https://core.telegram.org/bots/api#inputrichmessage) принимает ровно одно из `html`, `markdown`, `blocks`. Telegram возвращает структуру `rich_message.blocks`, а не исходный HTML. Обычный `sendMessage(parse_mode=HTML)` не поддерживает `details`; Rich Markdown не MarkdownV2.
- [Лимиты Rich](https://core.telegram.org/bots/api#rich-message-limits): 32 768 символов, 500 учитываемых блоков, 16 уровней вложения, 50 медиа, до 20 столбцов. Примерно после [8000 символов](https://telegram.org/blog/watch-apps-and-more#obscenely-rich-text-formatting-for-bots) возможна общая кнопка «Показать ещё». Обычный `sendMessage` — 4096 символов. Для файлов см. [тип и источник](media-and-custom-emoji.md).
- Получатель обычной статьи от бота не обязан иметь Premium. Ручной [редактор статей](https://telegram.org/blog/communities-editor-invisible-messages?setln=ru) для автора и [кастомные эмодзи](media-and-custom-emoji.md) имеют свои требования. Старый клиент может показать [предложение обновиться](https://telegram.org/blog/welcome-messages-buttons-TG-13/ru).
- Кнопка Telegram **«Переслать»** сохраняет тип сообщения; **«Копировать текст»** не обещает сохранить оформление. API [forwardMessage](https://core.telegram.org/bots/api#forwardmessage) возвращает сообщение, [copyMessage](https://core.telegram.org/bots/api#copymessage) — ID копии без ссылки на исходник. Защищённый контент не пересылается; при необходимости указать `protect_content: false`.
- Иногда Android может импортировать настоящий MIME `text/html`, но строка с тегами — не HTML-буфер, произвольное медиа таким путём не проверено. [Код клиента](https://github.com/DrKLO/Telegram/blob/master/TMessagesProj/src/main/java/org/telegram/ui/Components/ChatActivityEnterView.java#L14531-L14556).
- [editMessageText](https://core.telegram.org/bots/api#editmessagetext) при соблюдении ограничений позволяет заменить статью через `rich_message`. [sendRichMessageDraft](https://core.telegram.org/bots/api#sendrichmessagedraft) — временный предпросмотр, для сохранения нужен финальный вызов. При неоднозначной доставке не отправляй повтор вслепую.

[Проверка клиента](client-qa.md) · [Точный проверенный шаблон](../examples/telegram-rich-lab.html) · [Вход](../TELEGRAM_EDITOR.md)
