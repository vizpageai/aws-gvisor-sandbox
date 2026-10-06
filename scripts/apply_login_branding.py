"""Apply the ATL website palette to the Cognito managed login (sign-in) page.

Terraform applies this through terraform_data.atl_sign_in_branding in
terraform/chatgpt-auth.tf (AWS provider 5.x has no branding resource) and
re-runs it when this script or the logo changes. Reset to Cognito's look with
UseCognitoProvidedValues=True.

usage: python scripts/apply_login_branding.py
Terraform runs it from terraform/chatgpt-auth.tf, passing ATL_COGNITO_USER_POOL_ID
and ATL_COGNITO_CLIENT_ID; the defaults are the production pool and client.
"""

import copy
import os
import re
from pathlib import Path

import boto3

POOL = os.environ.get("ATL_COGNITO_USER_POOL_ID", "us-east-1_hT4ArhIzL")
CLIENT = os.environ.get("ATL_COGNITO_CLIENT_ID", "61nhpole2i44khde5l7m6sslug")
REGION = os.environ.get("AWS_REGION", "us-east-1")
LOGO = Path(__file__).resolve().parents[1] / "src/gvisor_chatgpt_app/static/atl-sandbox-logo.svg"

L = dict(
    bg="faf9f5ff",
    elev="ffffffff",
    sunken="f1efe7ff",
    ink="141413ff",
    ink2="3d3c38ff",
    muted="6b6a63ff",
    line="e6e3d8ff",
    strong="d3cfc1ff",
    accent="c15f3cff",
    accent_ink="9c4a2cff",
    hover="2c2b28ff",
    danger="b42318ff",
    danger_soft="fbe9e7ff",
    ok="2f7a57ff",
    ok_soft="e2f0e7ff",
)
D = dict(
    bg="1a1a18ff",
    elev="22221fff",
    sunken="2a2a27ff",
    ink="f2f0e8ff",
    ink2="d6d3c8ff",
    muted="a19e94ff",
    line="34332eff",
    strong="47453fff",
    accent="e0895fff",
    accent_ink="eda283ff",
    hover="ffffffff",
    danger="f19084ff",
    danger_soft="3d201cff",
    ok="6cc597ff",
    ok_soft="1f3a2cff",
)

client = boto3.client("cognito-idp", region_name=REGION)
BRANDING = client.describe_managed_login_branding_by_client(UserPoolId=POOL, ClientId=CLIENT)["ManagedLoginBranding"][
    "ManagedLoginBrandingId"
]
# Start from Cognito's complete default settings so every required key exists.
s = copy.deepcopy(
    client.describe_managed_login_branding(
        UserPoolId=POOL, ManagedLoginBrandingId=BRANDING, ReturnMergedResources=True
    )["ManagedLoginBranding"]["Settings"]
)
c, k = s["components"], s["componentClasses"]


def modes(fn):
    return {"lightMode": fn(L), "darkMode": fn(D)}


c["pageBackground"] = {"image": {"enabled": False}, "lightMode": {"color": L["bg"]}, "darkMode": {"color": D["bg"]}}
c["form"] = {
    **modes(lambda p: {"backgroundColor": p["elev"], "borderColor": p["line"]}),
    "borderRadius": 20.0,
    "backgroundImage": {"enabled": False},
    "logo": {"location": "CENTER", "position": "TOP", "enabled": True, "formInclusion": "IN"},
}
c["pageText"] = modes(lambda p: {"bodyColor": p["ink2"], "headingColor": p["ink"], "descriptionColor": p["muted"]})
c["primaryButton"] = modes(
    lambda p: {
        "defaults": {"backgroundColor": p["ink"], "textColor": p["bg"]},
        "hover": {"backgroundColor": p["hover"], "textColor": p["bg"]},
        "active": {"backgroundColor": p["ink"], "textColor": p["bg"]},
        "disabled": {"backgroundColor": p["sunken"], "borderColor": p["line"]},
    }
)
c["secondaryButton"] = modes(
    lambda p: {
        "defaults": {"backgroundColor": p["elev"], "borderColor": p["strong"], "textColor": p["ink"]},
        "hover": {"backgroundColor": p["sunken"], "borderColor": p["strong"], "textColor": p["ink"]},
        "active": {"backgroundColor": p["line"], "borderColor": p["strong"], "textColor": p["ink"]},
    }
)
c["alert"] = {
    **modes(lambda p: {"error": {"backgroundColor": p["danger_soft"], "borderColor": p["danger"]}}),
    "borderRadius": 12.0,
}
for part in ("pageHeader", "pageFooter"):
    c[part]["lightMode"] = {"borderColor": L["line"], "background": {"color": L["bg"]}}
    c[part]["darkMode"] = {"borderColor": D["line"], "background": {"color": D["bg"]}}
c["idpButton"]["standard"] = c["secondaryButton"]

k["buttons"] = {"borderRadius": 24.0}
k["input"] = {
    **modes(
        lambda p: {
            "defaults": {"backgroundColor": p["elev"], "borderColor": p["strong"]},
            "placeholderColor": p["muted"],
        }
    ),
    "borderRadius": 12.0,
}
k["inputLabel"] = modes(lambda p: {"textColor": p["ink"]})
k["inputDescription"] = modes(lambda p: {"textColor": p["muted"]})
k["focusState"] = modes(lambda p: {"borderColor": p["accent"]})
k["link"] = modes(lambda p: {"defaults": {"textColor": p["accent"]}, "hover": {"textColor": p["accent_ink"]}})
k["divider"] = modes(lambda p: {"borderColor": p["line"]})
k["optionControls"] = modes(
    lambda p: {
        "defaults": {"backgroundColor": p["elev"], "borderColor": p["strong"]},
        "selected": {"backgroundColor": p["ink"], "foregroundColor": p["bg"]},
    }
)
k["dropDown"] = {
    **modes(
        lambda p: {
            "defaults": {"itemBackgroundColor": p["elev"]},
            "hover": {"itemBackgroundColor": p["sunken"], "itemBorderColor": p["strong"], "itemTextColor": p["ink"]},
            "match": {"itemBackgroundColor": p["sunken"], "itemTextColor": p["accent"]},
        }
    ),
    "borderRadius": 12.0,
}
k["statusIndicator"]["lightMode"]["success"] = {
    "backgroundColor": L["ok_soft"],
    "borderColor": L["ok"],
    "indicatorColor": L["ok"],
}
k["statusIndicator"]["darkMode"]["success"] = {
    "backgroundColor": D["ok_soft"],
    "borderColor": D["ok"],
    "indicatorColor": D["ok"],
}
k["statusIndicator"]["lightMode"]["error"] = {
    "backgroundColor": L["danger_soft"],
    "borderColor": L["danger"],
    "indicatorColor": L["danger"],
}
k["statusIndicator"]["darkMode"]["error"] = {
    "backgroundColor": D["danger_soft"],
    "borderColor": D["danger"],
    "indicatorColor": D["danger"],
}
s["categories"]["global"]["colorSchemeMode"] = "DYNAMIC"

logo = LOGO.read_bytes()
# Cognito's SVG sanitizer allows only drawing elements: drop role/aria and title/desc.
logo = re.sub(rb'\s(role|aria-labelledby)="[^"]*"', b"", logo)
logo = re.sub(rb"\s*<(title|desc)[^>]*>.*?</>", b"", logo, flags=re.S)
# On the dark page the near-black tile needs a hairline to read as a tile.
dark_logo = logo.replace(b'fill="#141413"/>', b'fill="#141413" stroke="#47453f" stroke-width="10"/>', 1)
assets = [
    {"Category": "FORM_LOGO", "ColorMode": "LIGHT", "Extension": "SVG", "Bytes": logo},
    {"Category": "FORM_LOGO", "ColorMode": "DARK", "Extension": "SVG", "Bytes": dark_logo},
    {"Category": "FAVICON_SVG", "ColorMode": "LIGHT", "Extension": "SVG", "Bytes": logo},
    {"Category": "FAVICON_SVG", "ColorMode": "DARK", "Extension": "SVG", "Bytes": dark_logo},
]
s["components"]["favicon"] = {"enabledTypes": ["SVG"]}

result = client.update_managed_login_branding(
    UserPoolId=POOL, ManagedLoginBrandingId=BRANDING, UseCognitoProvidedValues=False, Settings=s, Assets=assets
)["ManagedLoginBranding"]
print(
    "updated",
    result["ManagedLoginBrandingId"],
    "cognito defaults:",
    result["UseCognitoProvidedValues"],
    "assets:",
    sorted({(a["Category"], a["ColorMode"]) for a in result.get("Assets", [])}),
)
