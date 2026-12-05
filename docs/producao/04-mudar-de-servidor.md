# Produção — 4. Mudar o sistema para outro servidor

Leva o HyBrazil Cases de um servidor para outro, com todos os cases, comentários e anexos. Por exemplo, do 80.5 para uma máquina nova.

O caminho é: backup no servidor atual → cópia para o novo → restauração → o pfSense passa a apontar para o novo.

O site fica fora do ar do backup até o fim da restauração. Com os dados de hoje (~2 GB), são alguns minutos. Faça num horário tranquilo.

## 0. Preparar o servidor novo

No servidor novo, siga os passos já conhecidos, **sem restaurar nada ainda**:

1. [Instalar o PostgreSQL e criar o banco](01-postgresql.md) (`criar-banco.sh`).
2. `git clone` em `/opt/hybrazil-cases` e `sudo bash scripts/producao/instalar.sh` ([guia 2, item 1](02-sistema-e-dados.md)).

Deixe para o fim o `publicar.sh` e a troca no pfSense. Enquanto isso, o servidor atual continua atendendo normalmente.

## 1. Backup no servidor atual (site parado)

```bash
cd /opt/hybrazil-cases
sudo git pull                                   # traz o backup.sh
sudo bash scripts/producao/backup.sh --nome mudanca --parar
```

`--parar` desliga o site **antes** do backup e o deixa desligado. Assim ninguém cria um case que ficaria fora do backup.

No fim, o script mostra a pasta, algo como `/var/backups/hybrazil-cases/mudanca-20261204-210000`, e as contagens.

## 2. Copiar para o servidor novo

Ainda no servidor atual, troque `NOME-DA-PASTA`, `usuario` e `IP-NOVO`:

```bash
sudo tar -C /var/backups/hybrazil-cases -cf - NOME-DA-PASTA | ssh usuario@IP-NOVO "tar -xf - -C ~"
```

O comando empacota a pasta e manda direto pela rede para a sua pasta pessoal no servidor novo, sem arquivo intermediário. Ele pede a senha do `usuario` no servidor novo.

## 3. Restaurar no servidor novo

```bash
cd /opt/hybrazil-cases
sudo bash scripts/producao/restaurar-backup.sh ~/NOME-DA-PASTA
```

Digite `RESTAURAR`. O resultado esperado é `Conferido: iguais as do momento do backup.`

## 4. Publicar no servidor novo

```bash
sudo bash scripts/producao/publicar.sh
```

O script cria o serviço na porta 8093, abre o firewall e liga `COOKIE_SECURE=true`, como no [guia 3](03-servico-e-pfsense.md).

## 5. Trocar no pfSense

Em *Services → HAProxy → Backend*, troque o endereço do servidor pelo **IP do servidor novo** (porta `8093`) e aplique. Em *Stats*, ele deve ficar UP.

Abra o domínio e confira se os cases estão lá, incluindo os mais recentes.

## 6. Desligar o servidor antigo

No servidor antigo, o site já está parado. Para ele não voltar a subir quando a máquina reiniciar:

```bash
sudo systemctl disable hybrazil-cases
```

Guarde o servidor antigo por alguns dias como reserva. Depois apague as cópias do backup, que têm todos os dados do sistema:

```bash
rm -rf ~/NOME-DA-PASTA                                          # no servidor novo
sudo rm -rf /var/backups/hybrazil-cases/NOME-DA-PASTA           # no antigo, quando não precisar mais
```

## Se algo der errado

Enquanto o pfSense não for trocado (passo 5), o servidor antigo está intacto. Para voltar atrás:

```bash
sudo systemctl start hybrazil-cases      # no servidor antigo
```

Se o pfSense já tiver sido trocado, volte o endereço do backend para o servidor antigo e religue o site nele.

## Backup no dia a dia

O mesmo script serve para backups normais, **sem parar o site**:

```bash
sudo bash scripts/producao/backup.sh
```

O banco e as contagens do `info.txt` saem do mesmo instante, mesmo com gente usando o site. Os backups ficam em `/var/backups/hybrazil-cases/`, que só o root lê. Para restaurar um deles: `sudo bash scripts/producao/restaurar-backup.sh <pasta>`.
