"""Тесты типа загруженного файла, режима совместимости и подписок на события."""
import json

from confdb.header_props import (compatibility_line, compatibility_short,
                                 event_name, event_subscription, kind_of,
                                 self_ref_uuid, source_ext, standard_attributes,
                                 version_noun)


def test_source_ext():
    assert source_ext('D:\\cf\\Расширение1.cfe') == '.cfe'
    assert source_ext('t.CF') == '.cf'
    assert source_ext('') is None
    assert source_ext(None) is None


def test_kind_of_prefers_file_extension():
    # .erf декодирует класс ExternalDataProcessor, поэтому тип корня
    # у внешнего отчёта неотличим от внешней обработки
    assert kind_of('ExternalDataProcessor', 'Внешняя обработка',
                   'D:\\Отчёты\\МойОтчёт.erf') == ('Внешний отчёт', '.erf')
    assert kind_of('ConfigurationExtension', 'Расширение конфигурации',
                   'Расширение1.cfe') == ('Расширение конфигурации', '.cfe')


def test_kind_of_falls_back_to_root_type():
    assert kind_of('Configuration', 'Конфигурация', None) == ('Конфигурация', None)
    assert kind_of('Configuration', 'Конфигурация', '') == ('Конфигурация', None)
    # type_ru допускается NULL — тогда английский stem
    assert kind_of('Configuration', None, None) == ('Конфигурация', None)
    # неизвестный тип и неизвестное расширение — как есть, без догадок
    assert kind_of('Something', 'Что-то', 'x.dat') == ('Что-то', '.dat')
    assert kind_of(None, None, None) == (None, None)


def test_version_noun():
    assert version_noun('Конфигурация') == 'конфигурации'
    assert version_noun('Расширение конфигурации') == 'расширения'
    assert version_noun('Внешняя обработка') == 'обработки'
    assert version_noun('Внешний отчёт') == 'отчёта'
    assert version_noun(None) == 'конфигурации'


def test_compatibility_of_configuration():
    assert compatibility_line('Configuration', '8.3.21') == '8.3.21'
    assert compatibility_line('Configuration', None) == 'не определён'
    assert compatibility_short('Configuration', '8.3.21') == '8.3.21'
    assert compatibility_short('Configuration', None) is None


def test_compatibility_of_extension_is_inherited():
    line = compatibility_line('ConfigurationExtension', '8.3.16')
    assert 'наследуется от основной конфигурации' in line
    assert '8.3.16' in line
    assert compatibility_line('ConfigurationExtension', None) \
        == 'наследуется от основной конфигурации'
    assert compatibility_short('ConfigurationExtension', '8.3.16') \
        == '8.3.16 (наследуется)'
    assert compatibility_short('ConfigurationExtension', None) \
        == 'наследуется от основной конфигурации'


def test_compatibility_of_processor_and_report_is_absent():
    for root in ('ExternalDataProcessor', 'ExternalReport'):
        assert compatibility_line(root, None) == 'не задаётся'
        assert compatibility_short(root, None) is None


def test_event_subscription_props():
    handler = 'bc07f408-470d-4021-9545-f072accda37a'
    src1, src2 = ('aaaaaaaa-0000-0000-0000-000000000001',
                  'bbbbbbbb-0000-0000-0000-000000000002')
    header = json.dumps({'header': [['1', [
        '1', ['3', ['1', '0', 'в отдельном файле'], '"ПодпискаТест"'],
        ['"Pattern"', ['"#"', src1], ['"#"', src2]],
        '"BeforeWrite_ПередЗаписью"', handler, '"ПриЗаписиДокумента"'],
        '0']]}, ensure_ascii=False)
    assert event_subscription('EventSubscription', header) == {
        'event': 'ПередЗаписью',
        'handler_uuid': handler, 'handler_method': 'ПриЗаписиДокумента',
        'sources': [src1, src2]}
    # не подписка и не заголовок вовсе — пустой словарь, а не исключение
    assert event_subscription('Catalog', header) == {}
    assert event_subscription('EventSubscription', 'не json') == {}
    assert event_subscription('EventSubscription', None) == {}
    assert event_subscription('EventSubscription',
                              json.dumps({'header': [['1', ['1']]]})) == {}


def test_event_name():
    # наружу — только русское имя события, как в конфигураторе
    assert event_name('"BeforeWrite_ПередЗаписью"') == 'ПередЗаписью'
    assert event_name('"Filling_ОбработкаЗаполнения"') == 'ОбработкаЗаполнения'
    # строка без английской части возвращается как есть
    assert event_name('"ПередЗаписью"') == 'ПередЗаписью'
    assert event_name(None) is None


def test_self_ref_uuid_positions():
    ref = 'aaaaaaaa-0000-0000-0000-000000000001'
    # справочник/документ/регистр: свой «источниковый» uuid в header[0][1][1]
    assert self_ref_uuid(json.dumps({'header': [['1', ['56', ref, 'x']]]})) == ref
    # константа: позиция [1] занята записью типа, uuid сдвинут в [4]
    constant = {'header': [['1', ['16', ['27', 'тип'], 'u2', 'u3', ref]]]}
    assert self_ref_uuid(json.dumps(constant)) == ref
    # у общего модуля и прочих такого uuid нет: None, а не выдуманное значение
    assert self_ref_uuid(json.dumps({'header': [['1', ['81', '0', '1']]]})) is None
    assert self_ref_uuid('не json') is None
    assert self_ref_uuid(None) is None


# -- стандартные реквизиты (пользователь 2026-12-15) ------------------------

def _cf_scalar_node(positions, length=61):
    """cf-узел скаляров header[0][1]: позиции подтверждены сверкой cf+dump."""
    node = ['56'] + ['0'] * (length - 1)
    for idx, value in positions.items():
        node[idx] = value
    return node


def _cf_header(node):
    return json.dumps({'header': [['1', node, '5']]})


def _cat_cf(code='3', desc='10', hier='0', owners=0):
    owners_node = ['0', str(owners)] + [
        ['"#"', '157fa490-4ce9-11d4-9415-008048da11f9',
         ['1', f'aaaaaaaa-0000-0000-0000-00000000000{i}']]
        for i in range(owners)]
    return _cf_header(_cf_scalar_node(
        {12: owners_node, 17: code, 18: '1', 19: desc, 37: hier}))


def _cat_xml(code='3', desc='10', hier='false', owners=0):
    own = ''.join(f'<xr:Owner uuid="aaaaaaaa-0000-0000-0000-00000000000{i}"/>'
                  for i in range(owners))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<MetaDataObject xmlns:xr="http://v8.1c.ru/8.3/xcf/readable">'
            '<Catalog uuid="225d7842-f8f4-4d0e-9173-7b0c9608e4af"><Properties>'
            f'<CodeLength>{code}</CodeLength>'
            f'<DescriptionLength>{desc}</DescriptionLength>'
            f'<Hierarchical>{hier}</Hierarchical>'
            f'<Owners>{own}</Owners>'
            '</Properties></Catalog></MetaDataObject>')


def test_standard_attributes_catalog_code_present_and_absent():
    for header in (_cat_cf(), _cat_xml()):
        names, disabled = standard_attributes('Catalog', header)
        assert 'Код' in names and 'Наименование' in names
        assert 'Ссылка' in names and 'ПометкаУдаления' in names
        assert not disabled
    # длина кода 0 — реквизита Код нет, и это явно поясняется
    for header in (_cat_cf(code='0'), _cat_xml(code='0')):
        names, disabled = standard_attributes('Catalog', header)
        assert 'Код' not in names
        assert 'Наименование' in names
        assert any('Код' in d and 'длина кода 0' in d for d in disabled)


def test_standard_attributes_catalog_hierarchy_and_owner():
    for header in (_cat_cf(hier='1', owners=2), _cat_xml(hier='true', owners=2)):
        names, _ = standard_attributes('Catalog', header)
        assert 'Родитель' in names and 'ЭтоГруппа' in names
        assert 'Владелец' in names
    names, _ = standard_attributes('Catalog', _cat_cf())
    assert 'Родитель' not in names and 'Владелец' not in names


def test_standard_attributes_cf_xml_parity():
    # одинаковые настройки в двух форматах дают одинаковый набор
    assert standard_attributes('Catalog', _cat_cf(code='0', hier='1', owners=1)) \
        == standard_attributes('Catalog', _cat_xml(code='0', hier='true', owners=1))


def test_standard_attributes_document_number():
    node = _cf_scalar_node({11: '1', 12: '11'})
    names, disabled = standard_attributes('Document', _cf_header(node))
    assert 'Номер' in names and 'Дата' in names and 'Проведен' in names
    assert not disabled
    node0 = _cf_scalar_node({11: '1', 12: '0'})
    names0, disabled0 = standard_attributes('Document', _cf_header(node0))
    assert 'Номер' not in names0
    assert any('Номер' in d for d in disabled0)


def test_standard_attributes_chart_of_accounts_order():
    # план счетов: код/наименование есть, порядок при длине 0 отсутствует
    node = _cf_scalar_node({22: '8', 23: '120', 25: '0'})
    names, disabled = standard_attributes('ChartOfAccounts', _cf_header(node))
    assert 'Код' in names and 'Наименование' in names and 'Родитель' in names
    assert 'Порядок' not in names
    assert 'ЭтоГруппа' not in names      # у плана счетов нет ЭтоГруппа
    assert not disabled                   # порядок absence не поясняется
    node2 = _cf_scalar_node({22: '8', 23: '120', 25: '8'})
    assert 'Порядок' in standard_attributes('ChartOfAccounts', _cf_header(node2))[0]


def test_standard_attributes_task_description():
    node = _cf_scalar_node({19: '14', 22: '150'})
    names, _ = standard_attributes('Task', _cf_header(node))
    assert 'Номер' in names and 'Наименование' in names
    assert 'БизнесПроцесс' in names and 'ТочкаМаршрута' in names


def test_standard_attributes_unsupported_and_unreadable():
    # регистры/формы/общие модули не несут этих стандартных реквизитов
    assert standard_attributes('InformationRegister', _cat_cf()) is None
    assert standard_attributes('CommonModule', _cat_cf()) is None
    assert standard_attributes('CatalogForm', _cat_cf()) is None
    # заголовок не читается — None («не определено»), а не выдуманный набор
    assert standard_attributes('Catalog', 'не json') is None
    assert standard_attributes('Catalog', None) is None
    assert standard_attributes('Catalog', json.dumps({'header': [['1', ['3']]]})) is None
    # скаляр на позиции кода не читается (узел вместо строки) — набор не выдумываем
    broken = _cf_scalar_node({17: ['0'], 19: '10', 37: '0'})
    assert standard_attributes('Catalog', _cf_header(broken)) is None


def test_xml_adapter_handles_bom():
    """Выгрузка хранит XML с BOM (dump.build декодирует utf-8, не utf-8-sig);
    адаптеры обязаны снимать BOM, иначе молча возвращают пустоту на реальных
    базах. Регрессия: register_props терял периодичность/режим записи."""
    from confdb.header_props import register_props
    bom = '\ufeff'
    assert standard_attributes('Catalog', bom + _cat_xml(code='0')) \
        == standard_attributes('Catalog', _cat_xml(code='0'))
    ir_xml = (bom + '<?xml version="1.0" encoding="UTF-8"?>'
              '<MetaDataObject><InformationRegister uuid="x"><Properties>'
              '<InformationRegisterPeriodicity>Day</InformationRegisterPeriodicity>'
              '<WriteMode>Independent</WriteMode>'
              '</Properties></InformationRegister></MetaDataObject>')
    lines = register_props('InformationRegister', ir_xml)
    assert any('Периодичность: день' in l for l in lines)
    assert any('независимый' in l for l in lines)


def test_xml_adapter_handles_exchange_plan_include_marker():
    """План обмена: за маркером confdb:include дописан Ext/Content.xml —
    XML самого объекта разбирается отдельно от состава."""
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<MetaDataObject><ExchangePlan uuid="x"><Properties>'
           '<CodeLength>36</CodeLength><DescriptionLength>150</DescriptionLength>'
           '</Properties></ExchangePlan></MetaDataObject>')
    appended = xml + '\n<!--confdb:include:Ext/Content.xml-->\n<Content/>'
    names, _ = standard_attributes('ExchangePlan', appended)
    assert 'Код' in names and 'Наименование' in names and 'ЭтотУзел' in names
