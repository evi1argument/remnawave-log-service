# Доставка и восстановление логов

## Что проверять при расхождении

| Наблюдение | Проверка |
| --- | --- |
| У ноды нет контрольной строки пять минут | [Таймер на ноде](LOG-DELIVERY.md), время UTC, сертификат и доступ к порту коллектора. |
| Метки есть, записей доступа нет | Проверьте активность ноды в панели и время записи `access.log`. На пустой ноде пауза ожидаема. |
| В Loki есть записи, файл не обновлялся десять минут | Проверьте текущий и предыдущий часы, свободное место и буфер `spool`. |
| Есть файл, но нет квитанции | Проверьте возраст файла, открытый дескриптор, `.archive-pending` и журнал архиватора. |
| Есть квитанция, но число строк отличается | Соберите все сегменты этого часа. Различайте время Xray, время Vector и час файла. Сравнение количества не доказывает совпадение содержимого. |

Команды для root на коллекторе показывают состояние без вывода клиентских строк.

```bash
cd /opt/logcollector
systemctl list-timers archive-upload.timer
systemctl show archive-upload.service -p Result -p ExecMainStatus
cat archive-state/batch.json
find spool/.archive-pending -name '*.log' -type f | wc -l
stat -c '%U %G %a' spool archive-state
pid=$(docker inspect -f '{{.State.Pid}}' logcollector-vector)
nsenter -t "$pid" -n curl -fsS http://127.0.0.1:9598/metrics |
  grep -E '^vector_(buffer_(max_)?size_bytes|component_(errors|discarded_events|sent_events)_total)'
```

Метрики доступны внутри сетевого пространства Vector. Порт 9598 не нужно публиковать. В `batch.json` время `at` задано в секундах Unix. Сравните `expected`, `verified`, `failed` и `deferred`. После трёх последовательных ошибок S3 оставшиеся файлы ждут следующего запуска. Время последней подтверждённой выгрузки обновляет только непустая партия без ошибок и отложенных файлов. При почасовом запуске и `SETTLED_MIN=65` от начала часа до выгрузки может пройти около трёх часов плюс задержка таймера и время передачи.

## Как устроен архив

Открытый файл остаётся на диске. Архиватор переносит кандидатов в закрытый каталог на том же разделе и проверяет открытые дескрипторы. Поздние записи за тот же час получают другой ключ. Не удаляйте `spool/.archive-pending`, сохранённый шифротекст или файлы проверки при повторном запуске. Перед изменением ключа или хранилища дождитесь пустой очереди.

- Объект имеет вид `raw/demo/2026/01/02/12.segment.<id>.<sha256>.log.age`. В имени указан SHA-256 исходных данных.
- Квитанции находятся в `/opt/logcollector/archive-state/receipts/raw/`. Каждая содержит ключ объекта, время проверки, число строк, размеры и обе контрольные суммы. В S3 также сохраняется `raw/.receipts/demo/…json`. Для восстановления сверяйте квитанции с независимой доверенной копией. Старые загрузки без квитанций требуют отдельной инвентаризации.
- Для S3 нужен HTTPS, curl с `--aws-sigv4`, доступ для PUT и HEAD к объектам и квитанциям в `raw/*`. Проверяйте поддержку условной записи `If-None-Match: *`, Content-MD5 и метаданных. Используется одиночный PUT. Составные загрузки не поддерживаются. Для закрытого бакета ответ 403 может означать недостаточные права чтения. Не открывайте бакет публично.
- Сохраните локальный каталог квитанций независимо от диска коллектора. Object Lock, срок удаления, сохранение прошлых версий и права на удаление задаются на стороне хранилища. Архиватор их не меняет. Срок для локального архива не ограничивает рост реестра.

## Проверка восстановления

Раз в месяц на доверенной машине выбирайте завершённый час с реальным трафиком. Нужны копия каталога `receipts`, Python 3.10+, age и AWS CLI с правом читать выбранные версии. Закрытый ключ остаётся на этой машине. Используйте защищённый временный раздел. Для отдельного S3-провайдера добавьте `--endpoint https://s3.example.org`. Для локальной копии или скачанного каталога Google Drive замените `--bucket …` на `--store /путь/к/архиву`. В корне должен быть каталог `raw`.

```bash
umask 077
mkdir -p "$HOME/restore-work"
python3 report/drill.py --receipts "$HOME/receipts" --node demo \
  --bucket example-logs --identity "$HOME/.config/age/keys.txt" \
  --work "$HOME/restore-work"
```

Без `--hour` проверяется час 48 часов назад. Скрипт проверяет все найденные сегменты выбранного часа, выполняет поиск и выводит сводку. Временная копия удаляется при штатном выходе. Пустая выборка или ошибка проверки завершают команду с ненулевым кодом. Сохраните результат и дату отдельно. Для ежемесячной проверки S3 в Linux используйте пользовательский таймер ниже. [Поиск в восстановленных файлах](../report/README.md)

Пример предполагает, что репозиторий лежит в `~/remnawave-log-service`, доверенные квитанции регулярно обновляются в `~/receipts/raw`, а AWS CLI настроен для чтения. Замените три демонстрационных значения. Таймер не копирует ключи или квитанции. Он работает, пока доступен пользовательский менеджер systemd, и догоняет пропущенный запуск при следующем входе.

```bash
cd "$HOME/remnawave-log-service"
install -d -m 700 "$HOME/.config/log-restore-drill" "$HOME/restore-work" "$HOME/.config/systemd/user"
umask 077
printf '%s\n' NODE=demo BUCKET=example-logs ENDPOINT=https://s3.example.org > "$HOME/.config/log-restore-drill/env"
install -m 644 report/systemd/log-restore-drill.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user start log-restore-drill.service
journalctl --user -u log-restore-drill.service -n 10
systemctl --user enable --now log-restore-drill.timer
```

## Сертификат для каждой ноды

Это дополнительный режим для работающей установки. В обычном режиме агент проверяет сертификат коллектора, а доступ к общему порту ограничивает сетевой фильтр. В режиме mTLS каждой ноде соответствуют свой сертификат, порт и внешний IPv4. Коллектор задаёт метку ноды по порту после проверки сертификата. Старый общий порт надо закрыть после перехода.

Сохраните исходные файлы Compose, Vector, сертификаты и правила доступа в закрытой резервной копии. Для генератора установите `python3-yaml`, для фильтра на коллекторе нужен `nftables`. Ниже `repo` указывает на каталог исходников. Команды рассчитаны на root. Адрес `192.0.2.10` замените внешним адресом агента. Не используйте уже занятые порты.

**На ноде** подготовьте ключ и кандидат конфигурации.

```bash
repo=$PWD
bash "$repo/scripts/client-cert.sh" /opt/logship/identity demo
cd /opt/logship
python3 "$repo/scripts/identity.py" vector.yaml docker-compose.yml /root/node-next --port 6101
```

Передайте по проверенному SSH только `identity/cert.pem` в `/opt/logcollector/vector/tls/peer-demo.pem` на коллекторе. У каждой ноды свой файл. Ключ `identity/key.pem` остаётся на ноде. Сертификат действует 730 дней. До истечения срока замените его через новый защищённый порт.

**На коллекторе** внесите в JSON все ноды. Разрешите у провайдера каждый порт только для соответствующего IPv4. Оставьте существующую фильтрацию 6000 до завершения перехода.

```bash
repo=$PWD
cd /opt/logcollector
umask 077
echo '{"demo":{"ip":"192.0.2.10","port":6101}}' > /root/peers.json
for mode in transition strict; do
  opts=()
  if [ "$mode" = transition ]; then opts+=(--transitional); fi
  python3 "$repo/scripts/identity.py" vector/vector.aggregator.yaml docker-compose.yml \
    "/root/$mode" --peers /root/peers.json "${opts[@]}"
done
nft -c -f /root/strict/peers.nft
install -m 600 /root/strict/peers.nft /opt/logcollector/peers.nft
install -m 644 "$repo/collector/systemd/log-service-peers.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now log-service-peers.service
nft list table inet log_service_peers
```

Пример установки файлов на коллекторе для этапа `transition`. Перед заменой проверьте различия с действующей конфигурацией. Если проверка не прошла, верните сохранённые файлы. Убедитесь, что после перезагрузки правила остаются активны.

```bash
cd /opt/logcollector
mode=transition
install -m 600 "/root/$mode/vector.yaml" vector/vector.aggregator.yaml
install -m 600 "/root/$mode/docker-compose.yml" docker-compose.yml
docker compose config -q &&
docker compose run --rm --no-deps --volume /vector-data vector validate --skip-healthchecks /etc/vector/vector.yaml &&
docker compose up -d --no-deps --force-recreate vector
```

**Переключайте ноды по одной.** На ноде установите файлы из `/root/node-next` и проверьте поступление контрольных строк, обычных записей и запись файла на коллекторе.

```bash
cd /opt/logship
install -m 600 /root/node-next/vector.yaml vector.yaml
install -m 600 /root/node-next/docker-compose.yml docker-compose.yml
docker compose config -q &&
docker compose run --rm --no-deps --volume /vector-data vector validate --skip-healthchecks /etc/vector/vector.yaml &&
docker compose up -d --no-deps --force-recreate vector
```

Когда переключены все ноды, повторите установку файлов коллектора с `mode=strict`. Проверьте `docker port logcollector-vector`, отсутствие 6000 и поступление данных с каждого нового порта. Закройте 6000 у провайдера. Для отката сначала восстановите защищённый переходный приёмник и только после этого возвращайте настройки агентов. Сохраните тома Vector и Loki.
