"""Build the review report and chart from completed local comparison results."""
import argparse
import csv
import hashlib
import html
import json
from pathlib import Path

from .evaluate import score


def build(directory):
    root=Path(directory)
    if json.loads((root/'progress.json').read_text()).get('status')!='completed':
        raise ValueError('Wait for every requested model to complete before building the report.')
    gold=json.loads((root/'review_gold.json').read_text())
    summaries=json.loads((root/'summary.json').read_text())
    results=[];rows=[]
    for row in summaries:
        from .compare_models import slug
        result=json.loads((root/'models'/(slug(row['model'])+'.json')).read_text())
        metrics=score(gold,{'grants':result['checked_extractions']})
        expected={c['id']:c for c in gold['cases']}
        known=[r for r in metrics['rows'] if expected[r['id']]['expected'].get('deadline_date') is not None]
        row={**row,'review_found':metrics['found'],'review_total':metrics['cases'],
             'dated_records_correct':sum(r['found'] and 'deadline_date' not in r['errors'] for r in known),
             'dated_records_total':len(known),'empty_responses':sum(c['status']=='completed' and not c.get('items') for c in result['requests'])}
        rows.append(row);results.append(result)
        (root/'models'/(slug(row['model'])+'-review.json')).write_text(json.dumps(metrics,ensure_ascii=False,indent=2))
    output={'review_gold_sha256':hashlib.sha256((root/'review_gold.json').read_bytes()).hexdigest(),'report_code_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'rows':rows}
    (root/'review_summary.json').write_text(json.dumps(output,ensure_ascii=False,indent=2))
    with (root/'summary.csv').open('w',newline='') as file:
        writer=csv.DictWriter(file,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    lines=['# Перевірка трьох локальних моделей на всіх джерелах','',
           'Один актуальний знімок 8/8 налаштованих початкових HTML-сторінок; помилок HTTP-збору немає. Кожна модель отримала однакові тексти, профіль і час перевірки, 14 частин аналізу. Обхід дочірніх сторінок у цьому експерименті вимкнений, щоб кожне початкове джерело гарантовано було перевірене.',
           '', 'Контекст — 16 384, вихід — до 6 000 токенів, температура 0, timeout 900 с. Thinking auto фактично вимкнув reasoning у двох моделях Qwen з його підтримкою. Прогрів окремо; налаштування користувача не змінювалися.', '',
           '| Модель | Успішні запити | Порожні відповіді | Контрольні записи | Відомі дати: правильно | Час аналізу |',
           '|---|---:|---:|---:|---:|---:|']
    for row in rows:
        lines.append(f"| {row['model']} | {row['units_ok']}/14 | {row['empty_responses']} | {row['review_found']}/{row['review_total']} | {row['dated_records_correct']}/{row['dated_records_total']} | {row['seconds']:.1f} с |")
    lines+=['','Час залежить також від довжини відповіді: модель із порожніми списками не слід називати кращою через короткий загальний запуск. MLX/nvfp4 і GGUF/Q4_K_M — різні реалізації, тому це практична перевірка встановлених моделей на цьому ПК.', '',
            '## Як читати оцінку','',
            '31 розмічений запис охоплює всі 8 джерел. Два записи NGI повторюють конкурси NLnet: це оцінка витягування записів зі сторінок, а не 31 незалежний грант. Зіставлення рахується до загальної дедуплікації. Початковий контроль на 24 записах збережено в моделях як gold_metrics; це інший знаменник.',
            '', 'Для дат знаменник — усі 21 записи з відомим дедлайном. Пропуск або відкинута непідтверджена дата не зараховується як правильна дата. Десять записів без дедлайну не збільшують цю оцінку. Назви зіставляються консервативно; описки та перефразування можуть знижувати підрахунок. Новинна сторінка розмічена частково.', '',
            '## Ручна звірка ключових фактів','',
            '- Restack і CodeSupply: прийом відкрився 03.09.2026, закриття 03.11.2026 о 12:00 CET; на дату знімка прийом уже відкритий, дедлайн ще попереду.',
            '- Startup EDGE: анонс майбутнього прийому, підтвердженої дати немає.',
            '- НФДУ: дати оцінювання не є дедлайнами; наведені в розмітці дати подання минули. UTC у джерелі не підтверджений.',
            '- EIC Accelerator: наступна дата 04.11.2026; STEP Scale Up — 25.11.2026, інвестиції. Загальні EIC-програми не дорівнюють конкретному відкритому конкурсу.',
            '- Сторінка ЄС містить п’ять конкретних записів CALL FOR PROPOSALS наприкінці: дедлайни 02.02.2027, 27.01.2027, 20.01.2027 та два по 04.02.2027. Загальні бюджети MFF/Horizon не можна видавати за суму для одного проєкту.', '',
            '## Виявлені обмеження','',
            '- qwen3.8:27b у режимі auto/без thinking часто повертає порожній items. У вихідних відповідях CodeSupply названо завершеним із майбутнім дедлайном, а вже відкриті NGI-конкурси — майбутніми. Вихідні відповіді збережено для перевірки.',
            '- qwen3.5:4b має одну помилку валідації на Restack; такий запит не є успішним пошуком із нульовим результатом. На сторінці ЄС ця модель витягла загальні програми, пропустивши конкретні оголошення.',
            '- Автоматичні перевірки працюють консервативно: варіант назви, якого немає дослівно в тексті, може завадити перевірці дати/статусу. Це обмеження всього pipeline, а не тільки LLM.',
            '- Право на участь і суми залишаються попередньою оцінкою; дослівна цитата не доводить правильності її тлумачення. Кількість карток не є показником якості.', '',
            '## Очищення й перевірка проєкту','',
            'Видалено старі артефакти й одноразові скрипти, старі результати моделей, порожню демонстраційну базу, кеші, проміжну збірку та дубль папки macOS-застосунку. Прибрано невикористовувані WebEngine/PDF, Playwright, FastAPI/Uvicorn та їхні зайві залежності з локального середовища. Середовище зменшилося приблизно з 1,5 GB до 485 MiB.',
            '', '64 тести пройшли після очищення залежностей; pip check не знайшов порушених залежностей. Збережено код, тести, розмітку, актуальний .app і ZIP, навчальні матеріали та користувацьку базу. Деталі — cleanup.json. Windows-бінарник на macOS не перевірявся.', '',
            '## Відтворення','',
            'Команди — у ../README.md. manifest.json містить digest моделей і SHA-256 коду/знімка. snapshot.json — спільні вхідні тексти; models/ — результати кожної моделі; requests.jsonl — вихідні відповіді після кожного запиту. Графік — comparison.html. Платні API не викликалися.']
    diagnostics_path=root/'diagnostics.json'
    if diagnostics_path.exists():
        lines += ['', '## Окрема діагностика одного оголошення', '', 'Ці запити виконано після основного порівняння. Вони не змінюють його метрики й не є повним повтором на восьми джерелах.']
        for diagnostic in json.loads(diagnostics_path.read_text()):
            checked=diagnostic.get('checked_items',[])
            checked_states=', '.join(f"{c.get('status')}, дедлайн {c.get('deadline_date')}" for c in checked) or 'немає перевірених карток'
            lines.append(f"- {diagnostic['model']}, thinking={diagnostic['thinking']}: валідний JSON — {diagnostic['valid']}; карток до перевірки — {len(diagnostic.get('items',[]))}; {diagnostic['elapsed_seconds']} с. Після перевірок: {checked_states}.")
        lines += ['', 'У повторі qwen3.5:4b початкова помилка JSON не відтворилася; її причина не встановлена, а базовий збій залишається у статистиці. У qwen3.8:27b з thinking=medium з’явилася картка Restack із правильними сирими датою та статусом, проте буквальні цитати не пройшли перевірку, тому застосунок залишив статус невідомим. Одного прикладу недостатньо для висновку про якість цього режиму на всіх джерелах. Деталі — diagnostics.json.']
    (root/'REPORT.md').write_text('\n'.join(lines))
    chart=[]
    for i,row in enumerate(rows):
        label=html.escape(row['model'])
        chart.append(f'''<section class="model"><div class="head"><strong>{label}</strong><span>{row['seconds']:.0f} с · {row['units_failed']} помилок · {row['empty_responses']} порожніх</span></div><div class="bar" title="Зіставлено контрольних записів"><i style="width:{row['review_found']/31*100:.2f}%;background:var(--chart-1,#37775c)"></i><b>{row['review_found']}/31</b></div><div class="bar" title="Правильні відомі дедлайни, пропуски включені у знаменник"><i style="width:{row['dated_records_correct']/21*100:.2f}%;background:var(--chart-2,#b98142)"></i><b>{row['dated_records_correct']}/21</b></div></section>''')
    document='''<!doctype html><html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
:root{--radius:12px;--font-sans:system-ui,sans-serif}*{box-sizing:border-box}html,body{margin:0;padding:0;background:transparent;color:var(--foreground,#192e29);font-family:var(--font-sans)}h2{font-size:19px;margin:0 0 12px}.legend{font-size:13px;color:var(--muted-foreground,#61766d);line-height:1.7}.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}.model{margin:21px 0}.head{display:flex;justify-content:space-between;gap:12px;font-size:14px;margin-bottom:8px}.head span{color:var(--muted-foreground,#61766d);font-size:12px}.bar{position:relative;height:23px;border:1px solid var(--border,#d6e0d8);border-radius:5px;overflow:hidden;margin:5px 0}.bar i{display:block;height:100%;opacity:.7}.bar b{position:absolute;left:9px;top:2px;font-size:12px;color:var(--foreground,#192e29)}p{color:var(--muted-foreground,#61766d);font-size:12px;line-height:1.55;margin:15px 0 0}@media(max-width:480px){.head{display:block}.head span{display:block;margin-top:4px}}
</style></head><body><h2>Однакові 8 джерел · три локальні моделі</h2><div class="legend"><span class="dot" style="background:var(--chart-1,#37775c)"></span>Зіставлено контрольних записів (із 31)<br><span class="dot" style="background:var(--chart-2,#b98142)"></span>Правильні відомі дедлайни (із 21)</div>'''+''.join(chart)+'''<p>Спільні тексти, профіль і час перевірки; thinking auto. У знаменник дат включено пропуски. Назви зіставляються автоматично; описки впливають на підрахунок. Два записи NGI повторюють NLnet. Це перевірка всього pipeline, а не незалежний рейтинг LLM.</p></body></html>'''
    (root/'comparison.html').write_text(document)
    print(json.dumps(rows,ensure_ascii=False,indent=2))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',nargs='?',default='evaluation/latest')
    build(parser.parse_args().directory)


if __name__=='__main__':main()
