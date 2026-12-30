"""Emails sent when someone requests a demo on the public website.

Table layout with solid colours, so that Outlook and Gmail show them correctly.
Nothing here links to the admin application.
"""
from html import escape
from urllib.parse import quote

SITE = 'https://avias-u6wg.onrender.com'
NAVY, TEAL, INK, MUTED, LINE, SOFT = '#172B3A', '#087E8B', '#24333F', '#5F7383', '#E1E8ED', '#F3F6F8'
FONT = "font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif"


def _page(preheader, headline, kicker, body, footer):
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:{SOFT}">
<div style="display:none;max-height:0;overflow:hidden">{preheader}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{SOFT}"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" bgcolor="#FFFFFF" style="width:100%;max-width:600px;border:1px solid {LINE};{FONT}">
<tr><td bgcolor="{NAVY}" style="padding:28px 36px 30px;border-bottom:4px solid {TEAL}">
<img src="{SITE}/brochure-logo.png" alt="AviaS" width="117" height="38" style="display:block;border:0;color:#FFFFFF;font-size:22px;font-weight:700">
<div style="margin-top:26px;color:#9FC9CE;font-size:13px">{kicker}</div>
<div style="margin-top:6px;color:#FFFFFF;font-size:25px;line-height:1.25;font-weight:700">{headline}</div>
</td></tr>
<tr><td style="padding:32px 36px;color:{INK};font-size:15px;line-height:1.65">{body}</td></tr>
<tr><td bgcolor="{SOFT}" style="padding:18px 36px;border-top:1px solid {LINE};color:{MUTED};font-size:12px;line-height:1.6">{footer}</td></tr>
</table>
</td></tr></table>
</body></html>'''


def _rows(pairs):
    cells = ''.join(
        f'<tr><td width="150" valign="top" style="padding:9px 12px 9px 0;border-bottom:1px solid {LINE};color:{MUTED};font-size:13px">{label}</td>'
        f'<td valign="top" style="padding:9px 0;border-bottom:1px solid {LINE};color:{INK};font-size:14px">{escape(str(value))}</td></tr>'
        for label, value in pairs if value)
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-top:1px solid {LINE}">{cells}</table>'


def _button(href, label):
    return (f'<table role="presentation" cellpadding="0" cellspacing="0"><tr><td bgcolor="{TEAL}" style="border-radius:6px">'
            f'<a href="{href}" style="display:inline-block;padding:13px 24px;color:#FFFFFF;font-size:14px;font-weight:700;text-decoration:none">{label}</a>'
            '</td></tr></table>')


def customer_email(lead, brochure_attached=True):
    """Confirmation to the person who asked. Returns (subject, html)."""
    disciplines = ''.join(
        f'<tr><td style="padding:11px 0;border-bottom:1px solid {LINE}">'
        f'<div style="font-weight:700;color:{NAVY};font-size:14px">{title}</div>'
        f'<div style="color:{MUTED};font-size:13px;line-height:1.55">{text}</div></td></tr>'
        for title, text in (
            ('Safety Management', 'Reports, risk assessment, investigations, actions and performance indicators.'),
            ('Quality Management', 'Audit plan, checklists, findings, corrective action and audit reports.'),
            ('Documentation Management', 'Controlled manuals, approval, distribution and acknowledgement.'),
        ))
    brochure_line = ('Our company brochure is attached to this email.' if brochure_attached else
                     f'You can read our company brochure on our website.')
    body = f'''
<p style="margin:0 0 16px">Dear {escape(lead.full_name)},</p>
<p style="margin:0 0 16px">Thank you for asking to see AviaS. We have received your request and will contact you to agree a time for the demonstration.</p>
<p style="margin:0 0 24px">AviaS is a connected management system for aviation organisations. It brings the work behind every flight into one place, so that a report, a finding or a manual change can be followed from start to finish. {brochure_line}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 28px;border-top:1px solid {LINE}">{disciplines}</table>
<div style="margin:0 0 8px;font-weight:700;color:{NAVY}">Your request</div>
{_rows([('Reference', lead.lead_ref), ('Organisation', lead.company),
        ('Areas of interest', lead.interested_modules),
        ('Preferred time', f"{lead.preferred_date or ''} {lead.preferred_time or ''}".strip())])}
<div style="margin:28px 0 8px">{_button(SITE + '/brochure.html', 'View the brochure online')}</div>
<p style="margin:24px 0 0">Kind regards,<br><strong style="color:{NAVY}">The AviaS Team</strong></p>'''
    footer = (f'You received this email because a demonstration was requested with this address at '
              f'<a href="{SITE}" style="color:{TEAL}">{SITE.split("//")[1]}</a>. '
              'If you did not request it, you can ignore this message.')
    return (f'Your AviaS demonstration request ({lead.lead_ref})',
            _page('We have received your request. Our company brochure is inside.' if brochure_attached else
                  'We have received your request.',
                  'Thank you for your interest in AviaS', 'Demonstration request received', body, footer))


def team_email(lead, delivery_note):
    """Notice to the AviaS team, with everything needed to reply. Returns (subject, html)."""
    reply = f'mailto:{quote(lead.email, safe="@")}?subject={quote("Your AviaS demonstration (" + lead.lead_ref + ")")}'
    body = f'''
{_rows([('Reference', lead.lead_ref), ('Name', lead.full_name), ('Organisation', lead.company),
        ('Position', lead.position), ('Email', lead.email), ('Phone', lead.phone),
        ('Country', lead.country), ('Organisation type', lead.org_type), ('Fleet size', lead.fleet_size),
        ('Employees', lead.employee_count), ('Areas of interest', lead.interested_modules),
        ('Preferred time', f"{lead.preferred_date or ''} {lead.preferred_time or ''}".strip()),
        ('Message', lead.message), ('Brochure email', delivery_note)])}
<div style="margin:26px 0 0">{_button(reply, 'Reply to this request')}</div>'''
    footer = f'Received from the AviaS website on {lead.submitted_at.strftime("%d %b %Y at %H:%M UTC")}.'
    company = ' '.join(lead.company.split())
    return (f'New demo request: {company} ({lead.lead_ref})',
            _page(f'{escape(lead.full_name)}, {escape(company)}', escape(company), 'New demonstration request', body, footer))
