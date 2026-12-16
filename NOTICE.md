# NOTICE

Модуль `src/confdb/v8` содержит алгоритм распаковки контейнеров 1С:Предприятие 8,
портированный из проекта **v8unpack** (https://github.com/saby-integration/v8unpack,
ранее — onec_dtools от Infactum), лицензия MIT, Copyright (c) 2015 infactum.

Из оригинала взята только часть, отвечающая за распаковку и декодирование
(чтение контейнеров, inflate, парсер «скобкофайлов», разбор метаданных).
Код сборки и обратной записи (encode/write-back) удалён полностью, как и
организаторы файлов и индексация.

Текст лицензии оригинала — в файле LICENSE.

---

Модуль `src/confdb/bsl_syntax.py` — проверка синтаксиса языка 1С (BSL). Это
собственная реализация на чистом Python (лексер и рекурсивный парсер), написанная
с нуля, а не перенос кода из Java-проекта BSL Language Server. В качестве
чек-листа грамматики языка использованы открытые ANTLR-грамматики
`BSLParser.g4` и `BSLLexer.g4` проекта **bsl-parser**
(https://github.com/1c-syntax/bsl-parser, лицензия LGPL-3.0-or-later,
Copyright (c) 2018-2026 Alexey Sosnoviy, Nikita Fedkin, Sergey Batanov и др.).
Из этого проекта не копировался ни исходный код, ни сгенерированный парсер —
воспроизведены только правила грамматики (структура языка), которые сами по себе
описывают публичный синтаксис BSL. Имена диагностик (`ParseError`,
`InvalidCharacterInFile` и т.п.) совпадают с именами BSL Language Server для
совместимости выдачи.

## Чтение табличных документов 1С

В `src/confdb/_mxl` включён модуль чтения и проекции JSON из [mxlbuilder 0.2.0](https://github.com/Zom31C/mxl-1c-builder). Для обновления используется `scripts/export_reader.py` из исходного проекта.

MIT License

Copyright (c) 2026 mxlbuilder contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
