"""Parse broker watchlist exports without using quote columns as stock codes."""
import csv
import io
import re
import zipfile
from pathlib import Path

from scripts.etl.tdx_sync.formats import stock_market

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000


def _excel_text(content):
    """Read workbook cells only; formulas/macros and external links are never executed."""
    if content.startswith(b'PK'):
        from openpyxl import load_workbook
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if len(archive.infolist()) > 2000 or sum(item.file_size for item in archive.infolist()) > 32 * 1024 * 1024:
                    raise ValueError('Excel 文件展开后过大')
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
            try:
                sheet = workbook.active
                rows = list(sheet.iter_rows(max_row=min(sheet.max_row or MAX_ROWS + 21, MAX_ROWS + 21), max_col=min(sheet.max_column or 128,128), values_only=True))
            finally:
                workbook.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError('Excel 文件损坏或格式不支持') from exc
    else:
        import xlrd
        try:
            workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
            try:
                sheet = workbook.sheet_by_index(0)
                rows = [sheet.row_values(index, end_colx=min(sheet.ncols,128)) for index in range(min(sheet.nrows,MAX_ROWS + 21))]
            finally:
                workbook.release_resources()
        except Exception as exc:
            raise ValueError('Excel 文件损坏或格式不支持') from exc
    def value(cell):
        if cell is None:return ''
        if isinstance(cell,float) and cell.is_integer():return str(int(cell))
        return str(cell)
    output=io.StringIO()
    writer=csv.writer(output,delimiter='\t',lineterminator='\n')
    writer.writerows([value(cell) for cell in row] for row in rows)
    return output.getvalue()


def parse_watchlist(content: bytes, filename: str):
    suffix = Path(filename).suffix.lower()
    if suffix not in ('.txt', '.csv', '.blk', '.ebk', '.xls', '.xlsx'):
        raise ValueError('请选择证券软件导出的 Excel、TXT、CSV、BLK 或 EBK 文件')
    if not content or len(content) > MAX_BYTES:
        raise ValueError('文件为空或超过 2 MB')
    workbook=content.startswith((b'PK',b'\xd0\xcf\x11\xe0'))
    if workbook:
        text=_excel_text(content)
    elif content.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = content.decode('utf-16')
    else:
        for encoding in ('utf-8-sig', 'gb18030'):
            try:
                text = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError('无法识别文件编码，请重新导出文本文件')
    if '\x00' in text:
        raise ValueError('文件不是可识别的自选股文本清单')
    lines = text.splitlines()
    if len(lines) > MAX_ROWS + 20:
        raise ValueError('单次最多导入 5000 条记录')
    items, skipped, seen = [], [], set()
    header = None
    delimiter = '\t' if '\t' in text else ',' if ',' in text else None
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.strip().startswith('#数据来源:'):continue
        fields = next(csv.reader(io.StringIO(line), delimiter=delimiter)) if delimiter else re.split(r'\s+', line.strip())
        fields = [field.strip().strip('"\'') for field in fields]
        if header is None and any(field in ('代码', '证券代码', '股票代码') for field in fields):
            header = fields
            continue
        index = next((header.index(key) for key in ('代码', '证券代码', '股票代码') if header and key in header), 0)
        token = fields[index] if index < len(fields) else ''
        token = token.upper().removeprefix('=').strip('"\'')
        if workbook and re.fullmatch(r'\d{1,5}',token):token=token.zfill(6)
        code, explicit_market = None, None
        match = re.fullmatch(r'(\d{6})\.(SH|SZ|BJ)', token)
        prefix = re.fullmatch(r'(SH|SZ|BJ)(\d{6})', token)
        block = re.fullmatch(r'([012])(\d{6})', token)
        if match:
            code, explicit_market = match.groups()
        elif prefix:
            explicit_market, code = prefix.groups()
        elif block:
            market, code = block.groups()
            explicit_market = {'0': 'SZ', '1': 'SH', '2': 'BJ'}[market]
        elif re.fullmatch(r'\d{6}', token):
            code = token
        if not code:
            skipped.append(dict(line=number, value=token[:80], reason='无法识别证券代码'))
            continue
        market = stock_market(code)
        if market == 'BJ':
            skipped.append(dict(line=number, value=token, reason='北交所股票已自动剔除'))
            continue
        if market not in ('SH', 'SZ') or explicit_market and explicit_market != market:
            skipped.append(dict(line=number, value=token, reason='仅支持沪深 A 股，或市场标识与代码不匹配'))
            continue
        stock = code + '.' + market
        if stock in seen:
            skipped.append(dict(line=number, value=stock, reason='文件内重复'))
            continue
        seen.add(stock)
        name_index = next((header.index(key) for key in ('名称', '证券名称', '股票名称') if header and key in header), 1)
        name = fields[name_index] if name_index < len(fields) else ''
        items.append(dict(ts_code=stock, name=name[:80], line=number))
    if len(items) > MAX_ROWS:
        raise ValueError('单次最多导入 5000 条记录')
    if not items:
        raise ValueError('文件中没有可导入的沪深 A 股代码')
    return dict(items=items, skipped=skipped)
