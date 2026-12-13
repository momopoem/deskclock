# DeskSide Clock の復元

対象は Raspberry Pi 5、64ビット版 Raspberry Pi OS Desktop（Debian 13、Python 3.13）、Wayland、通常の2パーティションMBR構成です。秘密鍵、環境ファイル、顔データ、カードイメージはリポジトリに追加しないでください。

## 元のOSごと戻す場合

Linuxで、バックアップ時に別の安全な場所に保存した鍵と信頼できるSHA-256を使用します。NAS上のファイルだけで照合しないでください。形式は gzip の後に OpenSSL enc AES-256-CBC、PBKDF2-SHA256 300000回、8バイトsaltです。CBC自体に改ざん検出機能はありません。復号先はカード総容量を超える空きのある暗号化済みローカル領域を選びます。

    bash recovery/unpack.sh /mnt/backup/card.img.gz.enc /safe/card.key /safe/card.sha256 /safe/restored.img

SHA-256、gzip、パーティション境界とext4識別子を確認し、新規ファイルだけを作成します。復元先のカードはイメージ以上の実バイト容量が必要です。稼働中のコピーには更新途中のデータが含まれ得ます。元のカードは保管し、Raspberry Pi Imagerのカスタムイメージで新品カードだけを選択してください。OSのカスタマイズは適用しません。初回起動前にLinuxで復元先のルートパーティションをアンマウントした状態でファイルシステムを検査してください。修復は複製に対してのみ行います。元機との同時起動は避けます。

## 新規OSにアプリだけ戻す場合

復元元として信頼できる元カードまたは上記イメージの第2パーティションを読み取り専用で別途マウントします。例えばLinuxで以下を実行します。

    loop=$(sudo losetup --read-only --find --show --partscan /safe/restored.img)
    sudo mkdir -p /mnt/clock-old
    sudo mount -o ro,noload "${loop}p2" /mnt/clock-old

新OSは元と同名・同UIDのデスクトップユーザーで準備し、デスクトップ自動ログイン、Wayland、I²C、カメラとGPIOの権限、ネットワーク、タイムゾーン、HDMIとタッチ設定を確認します。画面ロック等は運用に応じて設定してください。新規OSではGit、python3-venv、i2c-tools、gpiod、必要な日本語フォント・映像関連ライブラリを事前に導入します。復旧用リポジトリは ~/deskclock 以外に置きます。

    bash recovery/rebuild.sh --check "/mnt/clock-old/home/$USER"
    bash recovery/rebuild.sh --install "/mnt/clock-old/home/$USER"

一般ユーザーで実行します。既存の配置先には上書きしません。途中で失敗した場合は作成済みのファイルを確認し、退避してから再試行してください。元のGitコミットと個別設定を復元し、仮想環境を新規作成します。パッケージ一覧は実機由来で、配布元へのネット接続と対応するビルドが必要です。pipの配布物を同梱したオフライン復旧ではありません。ローカルのGit変更、OS全体や別サービスの復元には上のイメージ方式を使用します。

復元したユーザーサービス、環境ファイル、テレビ証明書と鍵の参照先、顔データのパスを点検してください。標準外の場所にあるファイルは別途戻します。必要ならテレビを再ペアリングします。照明やテレビへの影響を確認できるときに起動します。

    systemctl --user enable --now deskclock.service
    systemctl --user is-active deskclock.service
    sudo umount /mnt/clock-old
    sudo losetup -d "$loop"

再起動後にログイン操作なしで時計が表示されること、時刻同期、天気、タッチ、各センサー、顔認識、照明・テレビ、状態保持を確認します。復元テストが終わるまで元カードは再利用しないでください。
