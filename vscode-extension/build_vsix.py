#!/usr/bin/env python3
"""Pack this folder into a .vsix (no Node tools needed) and install it in VS Code.

  python vscode-extension/build_vsix.py           # build + install
"""
import json
import os
import shutil
import subprocess
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ["package.json", "extension.js", "media/view.html"]

pkg = json.load(open(os.path.join(HERE, "package.json"), encoding="utf-8"))
ident = f"{pkg['publisher']}.{pkg['name']}"
out = os.path.join(HERE, f"{pkg['name']}-{pkg['version']}.vsix")

manifest = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata>
    <Identity Language="en-US" Id="{pkg['name']}" Version="{pkg['version']}" Publisher="{pkg['publisher']}"/>
    <DisplayName>{pkg['displayName']}</DisplayName>
    <Description xml:space="preserve">{pkg['description']}</Description>
    <Categories>Other</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{pkg['engines']['vscode']}"/>
    </Properties>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
  </Assets>
</PackageManifest>
"""
types = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".html" ContentType="text/html"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
"""
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("[Content_Types].xml", types)
    z.writestr("extension.vsixmanifest", manifest)
    for f in FILES:
        z.write(os.path.join(HERE, f), "extension/" + f)
print("built", out)

code = shutil.which("code") or shutil.which("code.cmd")
if code:
    subprocess.run([code, "--install-extension", out, "--force"], check=True)
    print(f"installed {ident}. Reload the window (Ctrl+Shift+P > Reload Window) to see the button.")
