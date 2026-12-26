"""What a new project starts with, by kind. Each one runs/builds as is."""

from __future__ import annotations

import json
import re
from pathlib import Path

KINDS = ("python", "web", "android", "other")

_IGNORE = """__pycache__/
*.pyc
.venv/
.env
.env.*
*.pem
*.key
.gradle/
build/
local.properties
*.apk
*.aab
node_modules/
.DS_Store
"""

_WORKFLOW = """name: Build

on:
  push:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read

# A newer push replaces the build still running for the older one.
concurrency:
  group: build
  cancel-in-progress: true

jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: "21"
      - uses: gradle/actions/setup-gradle@v4
        with:
          gradle-version: "8.14.3"
      - run: gradle assembleDebug --console=plain
      - uses: actions/upload-artifact@v4
        with:
          name: apk
          path: app/build/outputs/apk/debug/*.apk
          retention-days: 7
"""

_SETTINGS = """pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositories {
        google()
        mavenCentral()
    }
}
rootProject.name = "@SLUG@"
include(":app")
"""

_ROOT_BUILD = """plugins {
    id("com.android.application") version "8.9.1" apply false
    id("org.jetbrains.kotlin.android") version "2.1.20" apply false
}
"""

_APP_BUILD = """import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "@PKG@"
    compileSdk = 35

    defaultConfig {
        applicationId = "@PKG@"
        minSdk = 26
        targetSdk = 35
        versionCode = (System.getenv("GITHUB_RUN_NUMBER")?.toIntOrNull() ?: 1)
        versionName = "0.1." + (System.getenv("GITHUB_RUN_NUMBER") ?: "0")
    }

    // The same signing key every time, so a new build installs over the old
    // one. Don't change or delete app.keystore.
    signingConfigs {
        getByName("debug") {
            storeFile = rootProject.file("app.keystore")
            storePassword = "android"
            keyAlias = "app"
            keyPassword = "android"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    compilerOptions { jvmTarget.set(JvmTarget.JVM_17) }
}
"""

_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <application
        android:allowBackup="true"
        android:icon="@drawable/ic_app"
        android:label="@string/app_name"
        android:theme="@android:style/Theme.Material.NoActionBar">
        <activity
            android:name=".MainActivity"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
"""

_ICON = """<vector xmlns:android="http://schemas.android.com/apk/res/android"
    android:width="108dp" android:height="108dp"
    android:viewportWidth="108" android:viewportHeight="108">
    <path android:fillColor="#1B1420" android:pathData="M0,0h108v108h-108z" />
    <path android:fillColor="#C084FC"
        android:pathData="M54,26 L62,46 L82,54 L62,62 L54,82 L46,62 L26,54 L46,46 Z" />
</vector>
"""

_ACTIVITY = """package @PKG@

import android.app.Activity
import android.graphics.Color
import android.os.Bundle
import android.view.Gravity
import android.widget.TextView

class MainActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(TextView(this).apply {
            text = getString(R.string.app_name)
            textSize = 28f
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.rgb(27, 20, 32))
        })
    }
}
"""

_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>@TITLE@</title>
</head>
<body>
  <h1>@TITLE@</h1>
</body>
</html>
"""


def package_name(slug: str) -> str:
    """A valid Android application id for a project."""
    return "app.ophelia.p" + re.sub(r"[^a-z0-9]", "", slug.lower())


def files_for(kind: str, slug: str, title: str, about: str) -> dict[str, bytes]:
    """{path: contents} for a new project."""
    from html import escape

    out = {"README.md": f"# {title}\n\n{about.strip()}\n", ".gitignore": _IGNORE}
    if kind == "python":
        out["main.py"] = (f'def main():\n    print({json.dumps(title, ensure_ascii=False)})\n'
                          '\n\nif __name__ == "__main__":\n    main()\n')
    elif kind == "web":
        out["index.html"] = _HTML.replace("@TITLE@", escape(title))
    elif kind == "android":
        pkg = package_name(slug)
        # In a string resource, quotes and backslashes are special too, and a
        # leading @ or ? would be read as a reference.
        label = escape(title, quote=False).replace("\\", "\\\\")
        label = label.replace("'", "\\'").replace('"', '\\"')
        if label[:1] in "@?":
            label = "\\" + label
        src = "app/src/main/"
        out.update({
            "settings.gradle.kts": _SETTINGS.replace("@SLUG@", slug),
            "build.gradle.kts": _ROOT_BUILD,
            "gradle.properties": "org.gradle.jvmargs=-Xmx2g -Dfile.encoding=UTF-8\n"
                                 "android.useAndroidX=true\n",
            "app/build.gradle.kts": _APP_BUILD.replace("@PKG@", pkg),
            src + "AndroidManifest.xml": _MANIFEST,
            src + "res/values/strings.xml": (
                "<resources>\n    <string name=\"app_name\">" + label
                + "</string>\n</resources>\n"),
            src + "res/drawable/ic_app.xml": _ICON,
            src + f"kotlin/{pkg.replace('.', '/')}/MainActivity.kt":
                _ACTIVITY.replace("@PKG@", pkg),
            ".github/workflows/build.yml": _WORKFLOW,
        })
    data = {p: t.encode("utf-8") for p, t in out.items()}
    if kind == "android":
        data["app.keystore"] = Path(__file__).with_name("app.keystore").read_bytes()
    return data
