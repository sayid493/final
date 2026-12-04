# BedrockVault — MCPE Mod Platformu

Modern, reklamsız, doğrudan sunucudan indirme destekli Minecraft Pocket Edition (MCPE / Bedrock) mod platformu.

## Kurulum ve Çalıştırma

Önce aşağıdaki ortam değişkenlerini tanımlayın; ardından uygulamayı yerel geliştirme için `127.0.0.1` üzerinde başlatın. Sunucuya dağıtımda reverse proxy ve HTTPS kullanın.

## İlk Admin Hesabını Güvenli Oluşturma

İlk başlatmada admin hesabı oluşturmak için aşağıdaki ortam değişkenlerini ayarlayın. Varsayılan admin kullanıcı adı veya şifresi yoktur; uygulama eksik ya da 16 karakterden kısa admin şifresiyle ilk kurulumu başlatmaz.

Linux/macOS:

```bash
export MCPE_ADMIN_USERNAME="kendi_admin_kullanici_adin"
export MCPE_ADMIN_EMAIL="you@example.com"
export MCPE_ADMIN_PASSWORD="en_az_16_karakterlik_uzun_ve_rastgele_bir_sifre"
export MCPE_SECRET_KEY="en_az_32_baytlik_rastgele_bir_anahtar"
python3 -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Windows PowerShell:

```powershell
$env:MCPE_ADMIN_USERNAME="kendi_admin_kullanici_adin"
$env:MCPE_ADMIN_EMAIL="you@example.com"
$env:MCPE_ADMIN_PASSWORD="en_az_16_karakterlik_uzun_ve_rastgele_bir_sifre"
$env:MCPE_SECRET_KEY="en_az_32_baytlik_rastgele_bir_anahtar"
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Gerçek parolaları veya anahtarları README, kaynak kodu ya da Git deposuna eklemeyin. Üretimde HTTPS arkasında çalıştırın.
