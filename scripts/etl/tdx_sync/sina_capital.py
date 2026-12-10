"""Bounded, dated Sina total-share observations; preserve archived page hashes."""
import re,html
from decimal import Decimal

def parse(blob,stock):
 text=blob.decode('gb18030',errors='replace');entries=[]
 for table in re.findall(r'<table[^>]*id="StockStructureNewTable\d+"[^>]*>(.*?)</table>',text,re.S|re.I):
  if '('+stock[:6]+')' not in table:raise ValueError('Stock identity does not match requested capital page')
  fields={}
  for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>',table,re.S|re.I):
   cells=[html.unescape(re.sub('<[^>]+>',' ',v)).strip() for v in re.findall(r'<td\b[^>]*>(.*?)</td>',row,re.S|re.I)]
   if not cells:continue
   for key,label in [('change_date','变动日期'),('announce_date','公告日期'),('total_shares','总股本')]:
    if label in cells[0]:fields[key]=cells[1:]
  if set(fields)!=set(('change_date','announce_date','total_shares')):continue
  for changed,ann,shares in zip(fields['change_date'],fields['announce_date'],fields['total_shares']):
   if not re.fullmatch(r'\d{8}',changed) or not re.fullmatch(r'\d{8}',ann):continue
   if '万股' not in shares:raise ValueError('Unexpected share unit')
   number=Decimal(shares.replace('万股','').replace(',','').strip())*10000
   if not number.is_finite() or number<=0:raise ValueError('Invalid positive total capital')
   entries.append(dict(ts_code=stock,change_date=changed,announce_date=ann,total_shares=str(number)))
 if not entries:raise ValueError('No dated capital entries')
 return entries
