plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
    id("com.chaquo.python")
}

android {
    namespace = "com.localqqagent.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.localqqagent.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.2.0"

        ndk {
            // pylolm 原生库仅提供 Android arm64-v8a
            abiFilters += listOf("arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
    }

    packaging {
        jniLibs {
            // 让 pylolm 的 .so 解压到 nativeLibraryDir，供 ctypes 直接加载
            useLegacyPackaging = true
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        buildPython("python3")
        pip {
            install("pylolm==0.1.5")
            install("qqbot-sdk==0.1.0")
            install("aiohttp==3.10.10")
            install("cryptography==42.0.8")
            install("yarl==1.9.3")
            install("multidict==6.0.4")
            install("frozenlist==1.4.0")
            install("jinja2==3.1.4")
            install("MarkupSafe==2.1.5")
        }
        extractPackages("pylolm", "qqbot")
    }
    sourceSets {
        getByName("main") {
            srcDir("../agent")
            srcDir("src/main/python")
        }
    }
}

dependencies {
    implementation(platform("androidx.compose:compose-bom:2024.10.01"))
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.8.7")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    debugImplementation("androidx.compose.ui:ui-tooling")
}
