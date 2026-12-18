# `qbt-orchestrator`

Orquestrador automático em escopo de usuário (`systemd --user`, Python 3 *stdlib-only*) que transforma um SSD local pequeno em um **buffer de staging inteligente** para o `qbittorrent-nox`, com **fatiamento automático (*bin packing*)**, **drenagem via SFTP (`rclone move`)** e **seeding sob demanda via SSHFS** quando o host remoto de armazenamento (ex.: laptop/NAS sob demanda) fica online.

---

## Principais Recursos

- **Isolamento estrito por tags:** torrents sem tag (ou com tags personalizadas) são **100% ignorados**.
- **Guarda de disco com histerese:** pausa downloads gerenciados ativos quando o espaço livre em `/` cai abaixo de `10.0 GiB` e retoma apenas quando volta a `>= 15.0 GiB`, preservando pausas manuais e torrents em `moving`.
- **Triagem automática (`auto`):** classifica torrents em:
  - `auto-single`: cabe inteiro no orçamento de staging → baixa em `staging_dir` e, ao concluir, drena via `rclone move --files-from-raw --ignore-times` (`chunk_size=255k` sobre SFTP direto) antes do `setLocation` para o mount SFTP (preservando `.<hash>.parts` em torrents seletivos e autorreparando arquivos truncados já realocados a partir de `staging_dir`).
  - `auto-batch`: total maior que o staging, mas todos os arquivos individuais cabem → seleciona lotes ótimos (Programação Dinâmica 0/1 com discretização de `16 MiB` + complementação exata + fallback *First-Fit Decreasing* para `> 500` arquivos), drena cada lote via `rclone move` (SFTP direto) e finaliza com `recheck` único.
  - `too-big`: contém ao menos um arquivo desejado maior que o teto teórico do SSD → mantido parado como alerta visual na WebUI.
- **Seeding sob demanda (`seed-laptop`):** inicia o seeding quando o servidor SFTP remoto fica online (com autorrecuperação via `recheck` e cooldown de 10 min) e pausa imediatamente ao desconectar — incluindo hook instantâneo `--on-disconnect` antes do `fusermount` e trava `chmod 500` no ponto de montagem.
- **Compatível com servidores SFTP restritos:** funciona mesmo quando o host remoto usa `ForceCommand internal-sftp` (sem shell SSH remoto).
- **Compatível com qBittorrent 4.x e 5.x:** detecta automaticamente a versão da WebAPI (`/api/v2/app/webapiVersion`) para alternar entre `stop`/`start` (`>= 2.11`) e `pause`/`resume` (`< 2.11`).

---

## Estrutura do Repositório

```text
qbt-orchestrator/
├── bin/
│   ├── qbt-orchestrator              # Orquestrador principal (Python 3 stdlib)
│   └── mount-torrents                # Montagem SSHFS portátil (lê config.json + hook --on-disconnect)
├── config/
│   ├── config.example.json           # Modelo de configuração operacional
│   ├── credentials.example.json      # Modelo de credenciais da WebUI (nunca versionar senhas)
│   └── qBittorrent.conf.snippet      # Chaves recomendadas/obrigatórias no qBittorrent.conf
├── systemd/
│   ├── qbt-orchestrator.service      # Unit Type=oneshot (systemd --user)
│   └── qbt-orchestrator.timer        # Timer periódico (a cada 2 min)
├── tests/
│   └── test_qbt_orchestrator.py      # Suíte de testes unitários (17 testes)
├── install.sh                        # Script instalador/desinstalador portátil
└── README.md
```

---

## Dependências

### Obrigatórias (no servidor onde roda o `qbittorrent-nox`)

| Dependência | Versão / Detalhes | Finalidade |
| :--- | :--- | :--- |
| **Python 3** | `>= 3.10` (**apenas biblioteca padrão**, zero `pip`/`venv`) | Execução do `qbt-orchestrator` e leitura de JSON no `mount-torrents`. |
| **`rclone`** | `>= 1.60` | Transferência de `auto-single` e lotes `auto-batch` via SFTP direto (`rclone move --files-from-raw --ignore-times`, `chunk_size=255k`). |
| **`sshfs`** | Qualquer versão recente | Montagem do diretório remoto de torrents para `setLocation` e seeding. |
| **`fuse3` / `fuse`** | `fusermount3` ou `fusermount` | Desmontagem segura no hook de saída do `mount-torrents`. |
| **`openssh-client`** | `ssh`, `ssh-keygen`, `ssh-keyscan` | Transporte SSH/SFTP autenticado por chave pública. |
| **`util-linux` & `coreutils`** | `mountpoint`, `timeout`, `chmod`, `install` | Validação de montagem e operações básicas de shell. |
| **`qbittorrent-nox`** | `>= 4.6` ou `5.x` (com WebUI habilitada) | Cliente BitTorrent controlado via WebAPI local. |

### Recomendadas

| Dependência | Finalidade |
| :--- | :--- |
| **`systemd` (sessão de usuário)** | `systemctl --user` para timer periódico e `systemd-run --user --scope` para manter o processo `sshfs` vivo após o término do serviço `Type=oneshot`. |
| **VPN / Rede privada (ex.: Tailscale / WireGuard)** | Recomendada para conectar o servidor ao host SFTP remoto com segurança. |

### Instalação das Dependências por Distribuição Linux

- **Debian / Ubuntu:**
  ```bash
  sudo apt update
  sudo apt install -y python3 rclone sshfs fuse3 openssh-client util-linux coreutils qbittorrent-nox
  ```
- **Fedora / RHEL / Rocky:**
  ```bash
  sudo dnf install -y python3 rclone fuse-sshfs fuse3 openssh-clients util-linux coreutils qbittorrent-nox
  ```
- **Arch Linux:**
  ```bash
  sudo pacman -S --needed python rclone sshfs fuse3 openssh util-linux coreutils qbittorrent-nox
  ```

---

## Instalação Rápida (Recomendada)

1. Clone o repositório e verifique as dependências:
   ```bash
   git clone <URL_DO_REPOSITORIO> qbt-orchestrator
   cd qbt-orchestrator
   ./install.sh --check-deps
   ```
2. Execute o instalador interativo:
   ```bash
   ./install.sh
   ```
   Ou em modo não-interativo (útil para automação/Ansible):
   ```bash
   ./install.sh --non-interactive \
     --qbt-url "http://127.0.0.1:5002" \
     --qbt-user "meu_usuario" \
     --staging-dir "$HOME/staging" \
     --mount-dir "$HOME/mnt/sftp-torrents" \
     --remote-host "198.51.100.10" \
     --remote-port 2022 \
     --remote-user "meu_usuario" \
     --remote-dir "/home/meu_usuario/Torrents" \
     --ssh-key "$HOME/.ssh/id_ed25519_sftp_torrents"
   ```

> [!IMPORTANT]
> Por padrão, o instalador **não sobrescreve** `config.json` nem `credentials.json` existentes (use `--force` se desejar recriá-los) e **não habilita** o timer enquanto `credentials.json` estiver com senha vazia.

### Para Desinstalar

```bash
./install.sh --uninstall
```
*(Remove scripts em `~/.local/bin` e units em `~/.config/systemd/user`, preservando diretórios de dados e configuração.)*

---

## Configuração Pós-Instalação

### 1. Credenciais da WebUI do qBittorrent

Edite `~/.config/qbt-orchestrator/credentials.json` (mantenha `chmod 600`) com o usuário e senha configurados na WebUI local:

```json
{
  "username": "seu_usuario",
  "password": "sua_senha_da_webui"
}
```

### 2. Ajustes no `qBittorrent.conf`

Pare o `qbittorrent-nox` antes de editar `~/.config/qBittorrent/qBittorrent.conf` e aplique as chaves descritas em `config/qBittorrent.conf.snippet`:

- `Session\DefaultSavePath=/home/<usuario>/staging`
- `Session\DiskIOType=SimplePreadPwrite` (**obrigatório** para estabilidade em FUSE/SSHFS; não use `MemoryMappedFiles`)
- `Session\Preallocation=false` (**obrigatório**)
- `Session\DiskIOReadMode=EnableOSCache` e `Session\DiskIOWriteMode=EnableOSCache`
- `Session\TorrentStopCondition=MetadataReceived` (recomendado para links `magnet:`)

Depois reinicie o `qbittorrent-nox`.

### 3. Chave SSH e `known_hosts` para o Host SFTP Remoto

1. Crie uma chave dedicada (sem passphrase para operação automática) e autorize a chave pública no host remoto:
   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519_sftp_torrents -C "qbt-orchestrator"
   ```
2. Registre a chave de host no `known_hosts` (com o servidor SFTP remoto ativo):
   ```bash
   ssh-keyscan -p 2022 -t ed25519 198.51.100.10 >> ~/.ssh/known_hosts
   ```
3. Valide o acesso SFTP via `rclone` (substitua host/porta/usuário/caminho conforme seu `config.json`):
   ```bash
   rclone lsd ":sftp,host=198.51.100.10,port=2022,user=meu_usuario,key_file=$HOME/.ssh/id_ed25519_sftp_torrents,known_hosts_file=$HOME/.ssh/known_hosts,shell_type=none,disable_hashcheck=true,md5sum_command=none,sha1sum_command=none,chunk_size=255k:/home/meu_usuario/Torrents"
   ```

### 4. Validação e Ativação do Timer

```bash
# Simulação segura sem alterar qBittorrent, disco ou state.json
~/.local/bin/qbt-orchestrator --dry-run --verbose

# Execução real única
~/.local/bin/qbt-orchestrator --verbose

# Habilitar timer periódico + linger (para rodar sem sessão de login aberta)
systemctl --user enable --now qbt-orchestrator.timer
loginctl enable-linger "$USER"
systemctl --user list-timers qbt-orchestrator.timer
```

---

## Instalação Manual (Sem `install.sh`)

```bash
mkdir -p ~/.local/bin ~/.config/qbt-orchestrator ~/.local/share/qbt-orchestrator ~/.config/systemd/user ~/staging ~/mnt/sftp-torrents
chmod 700 ~/.config/qbt-orchestrator ~/.local/share/qbt-orchestrator ~/staging
chmod 500 ~/mnt/sftp-torrents

install -m 700 bin/qbt-orchestrator ~/.local/bin/qbt-orchestrator
install -m 700 bin/mount-torrents ~/.local/bin/mount-torrents
install -m 600 config/config.example.json ~/.config/qbt-orchestrator/config.json
install -m 600 config/credentials.example.json ~/.config/qbt-orchestrator/credentials.json
install -m 644 systemd/qbt-orchestrator.service ~/.config/systemd/user/qbt-orchestrator.service
install -m 644 systemd/qbt-orchestrator.timer ~/.config/systemd/user/qbt-orchestrator.timer

# Edite ~/.config/qbt-orchestrator/config.json e credentials.json antes de habilitar
systemctl --user daemon-reload
```

---

## Guia de Uso (Tags na WebUI)

| Tag | Uso / Comportamento |
| :--- | :--- |
| *(sem tag)* | Fluxo manual livre — ignorado 100% pelo orquestrador. |
| `auto` | Entrada no pipeline. Após receber metadados, é promovido para `auto-single`, `auto-batch` ou `too-big`. |
| `auto-single` | Cabe inteiro no staging; ao completar 100% com o host SFTP online, é drenado via `rclone move --files-from-raw --ignore-times` (`chunk_size=255k`) antes do `setLocation` (com autorreparo de arquivos truncados já realocados), e vira `seed-laptop`. |
| `auto-batch` | Baixado e drenado em lotes ótimos via `rclone move`; após o último lote, faz `recheck` único e vira `seed-laptop`. |
| `too-big` | Contém ≥ 1 arquivo individual desejado maior que o teto seguro do SSD. Mantido parado como alerta visual. |
| `seed-laptop` | Reside no host remoto; inicia seeding automaticamente quando online e pausa imediatamente quando offline. |

### Casos Especiais

- **Torrent misto (1 arquivo `too-big` + restante cabe no SSD):**
  1. Desmarque (`priority = 0`) apenas o arquivo grande demais na WebUI e aplique a tag `auto` (removendo `too-big`, se já aplicada). O restante será baixado, drenado e promovido para `seed-laptop`.
  2. Quando o torrent já estiver em `seed-laptop` (apontando para `mount_dir`) e o host SFTP estiver online, marque o arquivo `too-big` para baixar diretamente no host remoto via SSHFS.
- **Autoseed de um `too-big` que já está no host remoto:**
  - Com o host SFTP online e montado, adicione o torrent com **`Save path` = `mount_dir`** e tag **`seed-laptop`** (não use `auto`). O orquestrador disparará `recheck` se necessário e gerenciará o seeding automaticamente.

---

## Testes e Diagnóstico

```bash
# Executar a suíte de testes unitários (sem precisar do qBittorrent rodando)
python3 tests/test_qbt_orchestrator.py -v

# Ver logs do serviço
journalctl --user -u qbt-orchestrator.service -n 50 --no-pager

# Ver estado persistido e log do sshfs
cat ~/.local/share/qbt-orchestrator/state.json
cat "/tmp/sftp-torrents-$(id -u).log"
```
