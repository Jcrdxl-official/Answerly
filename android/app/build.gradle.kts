plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val signingStoreFile = providers.environmentVariable("ANSWERLY_SIGNING_KEYSTORE_FILE").orNull
val signingStorePassword = providers.environmentVariable("ANSWERLY_SIGNING_KEYSTORE_PASSWORD").orNull
val signingKeyAlias = providers.environmentVariable("ANSWERLY_SIGNING_KEY_ALIAS").orNull
val signingKeyPassword = providers.environmentVariable("ANSWERLY_SIGNING_KEY_PASSWORD").orNull
val signingInputs = listOf(
    signingStoreFile,
    signingStorePassword,
    signingKeyAlias,
    signingKeyPassword
)
val releaseSigningConfigured = signingInputs.all { !it.isNullOrBlank() }
check(releaseSigningConfigured || signingInputs.all { it.isNullOrBlank() }) {
    "Set all ANSWERLY_SIGNING_* variables to sign the release APK."
}

android {
    namespace = "com.answerly.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.answerly.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 7
        versionName = "0.1.6"
    }

    if (releaseSigningConfigured) {
        signingConfigs {
            create("release") {
                storeFile = file(requireNotNull(signingStoreFile))
                storePassword = requireNotNull(signingStorePassword)
                keyAlias = requireNotNull(signingKeyAlias)
                keyPassword = requireNotNull(signingKeyPassword)
                storeType = "PKCS12"
            }
        }
        buildTypes {
            getByName("release") {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    jvmToolchain(17)
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.7")
    implementation("com.google.android.material:material:1.12.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("org.json:json:20250107")
}
