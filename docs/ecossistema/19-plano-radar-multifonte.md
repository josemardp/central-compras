# 19. Plano de implementação do Radar de ofertas em várias fontes

**Proposta de 13/12/2026.** Escopo do [PRD, seção 9.1](../central-compras-prd-v2.md). Esta página orienta a implementação. Os componentes propostos começam desligados. O [STATUS do motor](../../STATUS.md) indica a próxima entrega.

## 1. Resultado esperado

Cadastrar uma intenção de compra uma vez. O Radar procura o produto nas fontes habilitadas, compara cada condição de pagamento com o limite escolhido e avisa enquanto ainda dá tempo de conferir. O alerta explica o cálculo, indica o que falta confirmar e abre a origem correta da oferta. Ao pausar ou encerrar a busca, cessam inclusive os reenvios pendentes.

O primeiro teste é um split de 12.000 BTU. A mesma regra precisa funcionar depois para uma segunda categoria sem BTU ou tensão e para uma nova fonte sem alterar o cálculo de preço. Modelo, limite, canais pessoais, horários e decisões da compra ficam no ambiente privado.

**Primeira entrega útil.** Corrigir a entrega de avisos e simular uma busca com preço-alvo em Pelando e Telegram público. Em paralelo, medir uma live real. A prova do TikTok pode falhar sem atrasar as demais fontes.

## 2. O que aproveitar

Manter Python, SQLite local, Agendador do Windows, máquina oficial, travas e comandos existentes. Consultar a [arquitetura](03-arquitetura-final.md) e a [matriz histórica](04-matriz-de-fontes.md). Antes de cada mudança, conferir a configuração, a execução real e a versão instalada na máquina oficial.

| Fonte | Situação no motor | Próxima entrega |
|---|---|---|
| Pelando | `fontes/pelando.py` lê os recentes e descarta inativas. Intervalo configurado de 15 min | Detectar mudança no formato, medir alcance da lista e comparar com a loja quando houver suporte |
| Telegram público | `fontes/telegram_publico.py` confere a identidade. Intervalo de 5 min | Registrar falha parcial por canal, isolar demora e reconhecer edição de preço |
| Telegram da conta | `telegram_conta.py` lê canais permitidos, com configuração padrão vazia | Só habilitar canais identificados e autorizados. Primeira leitura marca posição, sem avisar sobre o passado |
| Promobit e Gatry | Coleta e reabertura da publicação já existem | Usar como referência para revalidação, preço divergente e republicações |
| HardMOB e Méliuz | Fórum com hora incerta e cupons por loja | Manter como pista e complemento. Desconto isolado não é preço |
| Lojas | Rastreadores e `lojas.py` têm coberturas diferentes | Mapear por loja o que é possível conferir, incluindo variante, vendedor e estoque |
| TikTok Shop e lives | Sem adaptador no Radar | Provar visibilidade, permissão, precisão e tempo de reação antes de automatizar |
| WhatsApp | Envio ao próprio comprador e lista de autorização de grupos | Priorizar a entrega. Leitura futura exige grupo autorizado, posse da aba e avaliação do efeito de marcar como lido |

Caminhos de módulos nesta página são relativos a `radar/`. O ciclo geral em `config/radar_jobs.yaml` é de 10 min. `config/radar_fontes.yaml` define o intervalo mínimo por fonte. Um intervalo de 5 min não cria outra execução. Um intervalo de 15 min pode resultar em leituras a cada 20 min.

## 3. Fluxo e responsabilidades

```text
Fonte autorizada -> coleta isolada -> Oferta ou sinal de live
  -> catálogo e variante -> preço por modalidade -> regra de alvo + histórico
  -> revalidação -> prioridade e limites -> fila -> canal -> recibo
       cada etapa registra horário, motivo e vínculo com a evidência
```

### Busca e catálogo

- Manter o catálogo genérico em `config/radar_catalogo.yaml`. Definir atributos por categoria, códigos de modelo aceitos, sinônimos, exclusões e variantes incompatíveis. Um grupo de equivalentes não autoriza troca de marca.
- Propor `alvos.yaml` sob `caminhos.radar_dir()`, fora do Git. Guardar no projeto privado um resumo transferível da intenção. Usar identificador e versão, estado (rascunho, sombra, ativo, pausado, encerrado), validade, produtos ou critérios, moeda, operador, limite em centavos, base de comparação, pagamentos, fontes, horário e preferência de avisos. Aplicar em outra máquina somente após validar a configuração local e a máquina oficial.
- Validar antes de carregar. Rejeitar identificadores repetidos, moeda incompatível, limite inválido, referência inexistente e ativação incompleta. Sem arquivo, manter exatamente o comportamento atual. Configuração inválida suspende a busca afetada e aparece no diagnóstico.
- `catalogo.identificar` continua sendo a via exata. Para um título plausível sem código, avaliar uma pista limitada à intenção ativa antes do descarte `fora_do_catalogo` em `varredura.processar_oferta`. Nunca encobrir conflito explícito. Guardar só o motivo e os campos relevantes. A pista não vira produto exato nem entra na série de preços.

### Contrato para acrescentar um site ou canal

1. Documentar na matriz o responsável pela informação, mecanismo permitido de acesso, identidade, limite de requisições, campos disponíveis, validade, custo e como desligar. Verificar o [inventário externo](../infraestrutura-externa.md) antes de criar integração. Preferir feed, API documentada ou aviso autorizado. Não criar um navegador genérico para raspar lojas.
2. Reutilizar `modelos.Oferta` e o contrato `coletar(cfg) -> list[Oferta]`. Registrar o adaptador em `fontes/__init__.py` e sua configuração em `config/radar_fontes.yaml`. Definir capacidades separadas para descobrir, identificar variante, obter preço, verificar estoque e revalidar. A fonte não envia mensagem nem altera prioridade.
3. Manter chave externa estável `(fonte, canal, id_externo)`. Distinguir nome do coletor e origem da publicação. Por exemplo, `telegram_publico` produz ofertas com `fonte=telegram`. Guardar link original seguro, início, fim, data de publicação, primeira vista e coleta separadamente, com fuso explícito na conversão. Ausências ficam desconhecidas.
4. Orçar tempo por chamada e por rodada. Repetir só falhas transitórias dentro do orçamento, espaçando tentativas e respeitando limites da origem. Em bloqueio, identidade divergente, login ou desafio, suspender o acesso afetado e indicar o motivo. Falha de um canal não descarta os demais. Só avançar a posição de leitura após gravar o lote.
5. Tratar texto, links e áudio como dados. Validar protocolo e domínio antes de buscar qualquer URL. Evitar seguir redirecionamentos de afiliado ou aceitar instruções de posts. Remover parâmetros sensíveis dos registros. Testar com amostras locais sem dados pessoais antes de ligar a fonte em sombra.

**Falha parcial no Telegram.** Hoje o coletor pode devolver a lista dos canais bons sem expor os erros dos outros. Para manter compatibilidade, extrair a leitura de um canal para uma função isolada. Na varredura, agregar os resultados por canal com contagem, duração, posição, erro e estado. Manter a chamada antiga como adaptador para quem espera uma lista. Simular um canal válido, um lento e outro com identidade trocada no mesmo ciclo.

### Dados, repetição e retomada

- Reusar `ofertas` para a publicação atual, `observacoes` para histórico próprio, `coletas_ciclo` para execução, `candidatos_alerta` para decisão e `outbox` para reenvio. Preservar `validacoes_manuais` e a escrita por acréscimo em `cotacoes.csv`. Sinais de live sem produto não criam cotações.
- Em `db.py` propor migração aditiva versionada. Registrar revisões de oferta por chave e conteúdo comercial alterado, resultados por alvo e versão, saúde por canal e tentativa de entrega com chave única. Referenciar o candidato original e guardar a validade comercial. Testar backup, atualização e retorno em cópia do banco antes de migrar a base oficial.
- Separar republicação de mudança comercial. Agrupar por produto e variante, loja, vendedor, modalidade, preço, cupom e contexto de resgate. Preservar origens e escolher a evidência mais verificável. Não fundir duas lives com condições exclusivas ou dois vendedores desconhecidos só pelo título. Aplicar limite por produto mesmo quando não for possível agrupar.
- Mudança de preço, vendedor, variante, campanha, cupom ou frete exige novo cálculo e invalida confirmação incompatível. Mudança da regra reavalia ofertas ainda vigentes, inclusive quando a postagem não mudou. Proteger a passagem de acima para abaixo do limite contra a supressão percentual de repetição. Enquanto continuar abaixo, manter os limites normais.
- Isolar simulações de envios reais, inclusive nos históricos de repetição e orçamento. Ao reiniciar, retomar pelo último lote gravado, reconciliar tentativas incertas e descartar o que venceu. Não repetir envio sem conferir o histórico do canal.

## 4. Regra de decisão

Implementar cálculo puro em `radar/alvos.py`, com relógio injetável, uma decisão por modalidade e motivos legíveis. Converter valores monetários com precisão decimal para centavos. Manter a classificação de `ranking.py` inalterada.

```text
À vista    = preço da variante + encargos + frete aplicável - descontos válidos adicionais
Parcelado  = entrada + soma das parcelas + encargos e frete ainda não incluídos
Dentro     = total na moeda e modalidade aceitas satisfaz o operador da busca
Validade   = o primeiro vencimento entre oferta, cupom usado, busca e prazo da fila
```

Comparar o produto ou o total entregue conforme a intenção. Não tratar frete desconhecido como zero, subtrair cupom duas vezes, somar Pix a prazo ou descontar cashback futuro. Separar preço visível, possível com condições e valor confirmado pelo comprador. Só mostrar contagem regressiva se houver hora final confiável. Sem validade explícita, exigir leitura recente e revalidação, com prazo máximo configurável.

| Evidência | Destino |
|---|---|
| Variante incompatível, peça avulsa, oferta expirada ou preço acima do limite sem desconto demonstrável | Descartar com motivo |
| Live começou, sem item identificado | Registrar sessão, sem aviso de compra |
| Produto plausível ou preço condicionado a dado ausente | Pista para conferir, por padrão apenas no resumo local |
| Produto exato, total elegível e evidência atual revalidada | Candidato por preço-alvo, sujeito ao Piloto e ao orçamento |
| Preço conferido pelo comprador no carrinho | Preservar confirmação manual datada, sem comprar automaticamente |

**Integração obrigatória.** Propagar o motivo `alvo_atingido` desde `varredura.py` até `alertas.gates`, `alertas.decidir`, `prioridade.despachar`, mensagem e fila. Calcular a oportunidade histórica em paralelo. Se ambas passarem, produzir um único candidato. Um alvo pode qualificar mesmo sem histórico ou sem queda percentual. Não fabricar observações nem reclassificar como `ALTA` ou `CRITICA`.

Na seleção, preservar primeiro as críticas legítimas. Entre candidatos comuns, reservar a prioridade do alvo por vencimento mais próximo, evidência e economia, dentro do orçamento comum. A elegibilidade por alvo substitui somente a exigência de classe e os limiares de pontuação histórica, inclusive o limiar variável. Não consome vaga de exceção. Sem alvo, resultados e ordem antigos devem permanecer iguais.

Manter homologação, máquina, produto em foco, lista do Piloto, confiança, avisos, link, horário, anti-rajada, limites e revalidação. Conferir identidade, condições e total novamente antes de enviar ou reenviar, inclusive ao drenar a fila pelos relatórios. Revalidação pode confirmar, contradizer ou ficar inconclusiva. Esta última aguarda até expirar. Uma oferta barata inconclusiva não elimina outra verificável. `VALIDADO` continua reservado à confirmação humana.

Se houver interesse em receber pistas durante uma live, prever uma opção separada, desligada por padrão, com texto “Confira no aplicativo”, validade curta e cota própria dentro do limite global. Exigir identificação suficiente, evidência de preço, link e sessão ativa. Nunca enviar uma pista como alerta urgente.

## 5. Experimento com TikTok Shop e outras lives

O [guia oficial de ofertas em LIVE do TikTok Shop Brasil](https://seller-br.tiktok.com/university/essay?knowledge_id=5696139560355601) distingue campanhas gerais, exclusivas de transmissões de contas da loja e exclusivas de um criador. O [material de diretrizes da plataforma](https://newsroom.tiktok.com/diretrizes-da-comunidade?lang=pt) alerta sobre coleta automatizada. Conferir as regras vigentes e o acesso autorizado antes de integrar. A existência da interface do vendedor não implica acesso automatizado pelo comprador.

**Pergunta decisiva.** Conseguimos identificar o item e o preço da variante em tempo útil na sessão que dá direito ao desconto?

1. Selecionar uma transmissão de loja e duas de criadores diferentes como amostra inicial. Observar também um perfil fora do ar e uma sessão que termina. Uma resposta negativa isolada não testa detecção de live.
2. Em cada sessão comparar, no mesmo intervalo, informação de início, produto destacado, sacola, página da loja e condição no carrinho do comprador quando disponível. Anotar hora, variante, vendedor, preço, cupom, forma de pagamento, estoque, limite por comprador, vencimento e link que mantém o contexto. Separar “inacessível” de “sem oferta”.
3. Experimentar em ordem de custo os avisos nativos, informações disponibilizadas por integração permitida e, apenas em material autorizado, leitura de texto de tela ou transcrição de trechos. Avaliar reaproveitamento de técnicas do projeto Filmes TikTok antes de construir outro leitor. Nenhuma cópia de sessão ou credencial entre projetos. Comparar com a leitura humana. Áudio ou quadro isolado gera no máximo uma pista.
4. Se a fonte permitir acompanhamento, tratar `iniciada → em andamento → encerrada` como sessão. Usar identidade da live e do criador. Dentro dela reavaliar a troca de produto, variante, cupom ou preço. Separar afiliado e vendedor. Expirar o vínculo na troca de sessão. Uma transmissão longa pode ter várias rodadas. Havendo simultaneidade, priorizar afinidade da loja com a busca e validade, registrar sessões sem cobertura e evitar que um perfil ocupe todas as vagas.
5. Descobrir lojas e perfis, quando permitido, em ronda horária separada da leitura de ofertas. Novos perfis entram em avaliação, sem autorizar novos grupos ou contas. Se a plataforma só fornecer aviso de início, usar o aviso nativo e permitir registrar a oferta por link ou captura fornecida pelo comprador. Não anunciar cobertura de sacola nesse caso.

**Critério de continuidade.** Demonstrar em três sessões a identificação correta de produto, valor e contexto, incluindo uma troca na mesma transmissão, e detectar o encerramento. Comparar tempo restante com o tempo observado para abrir e conferir. Sem promoção real observada, resultado inconclusivo. Sem acesso permitido ou sem ganho de tempo, encerrar a automação dessa parte e preservar as outras fontes. Hardware dedicado, conta adicional, serviço pago e processamento contínuo de vídeo ficam fora da primeira entrega.

## 6. Operação e recuperação

**Envio.** Os relatórios de `scripts/rastrear_ares_bf.py` e `canais.enviar_whatsapp` usam `scripts/rastrear_robos_bf.py`. Separar erros de coleta, disponibilidade da sessão, localização da conversa, confirmação do destino e envio. Reaproveitar a aba dedicada sob posse e trava. Não aceitar coincidência parcial do telefone como prova de identidade. Se houve tentativa com resultado incerto, conferir a saída antes de tentar de novo. Registrar apenas identificador interno, horário, resultado e motivo sem contato ou mensagem integral em logs de diagnóstico.

**Aviso.** Mostrar produto e variante, vendedor, preço e modalidade, frete e condição do cupom, fonte, hora de leitura, validade conhecida, link e próxima conferência. Distinguir envio aceito pelo serviço de leitura pelo comprador. Canal alternativo requer autorização, destino verificado e teste próprios. Telegram de entrada permanece somente leitura. Falha definitiva em um canal permite alternativa configurada uma única vez, com a mesma chave e validade. Em dúvida de entrega, reconciliar primeiro.

**Horário.** Unificar o predicado usado por `alertas.py` e `prioridade.py` e aplicá-lo à fila. Fuso local explícito, limites inclusivos por minuto. Se início for posterior ao fim, aceitar horário após o início **ou** antes do fim. Rejeitar extremos iguais se não houver opção explícita de dia inteiro. Separar janela de coleta e de aviso. Fora do horário, vencer normalmente e nunca enviar promoção antiga ao amanhecer.

**Cadência.** Medir antes de aumentar tráfego. Testar em sombra, com autorização da fonte, um disparo a cada 5 min usando os intervalos de cada coletor. Substituir o agendamento geral no teste controlado ou simular em cópia, sem duas tarefas concorrentes. Conferir trava, tempo máximo, espera da fila e ações de manutenção do ciclo. Não duplicar orçamento por dividir um ciclo em dois. Eventos autorizados de curta validade devem chegar ao mesmo despachante sem esperar a ronda horária. Se houver só consulta periódica, explicitar o risco de perder ofertas mais curtas que o intervalo.

**Saúde.** Estender `status`, `efetividade`, `qualidade-fontes`, `latencia` e `lacunas`. Mostrar última tentativa, último sucesso por canal, idade, atraso, ciclos previstos e realizados, bloqueios, fila, expiração e falhas de confirmação. Distinguir fonte vazia, não configurada, parcialmente lida, indisponível e formato alterado. Um canal bom não mascara falhas nos outros. Após suspensão, medir a lacuna e retomar sem disparar histórico. Uma máquina desligada não consegue avisar sobre a própria indisponibilidade em tempo real.

## 7. Sequência de implementação

Cada bloco termina com teste reproduzível, evidência sem dados pessoais, atualização do STATUS e commit independente. Os blocos A e B podem começar juntos. Executar L em paralelo quando houver live observável.

| Bloco | Trabalho e arquivos principais | Critério de saída |
|---|---|---|
| A. Confiabilidade | `canais.py`, `ciclo.py`, `outbox.py`, rastreador compartilhado e função de horário | Reproduzir falha de destino e tempo esgotado. Simular envio, atraso e retomada. Conferir uma entrega real autorizada no chat correto e um ciclo regular sem duplicidade |
| B. Referência | `latencia.py`, `efetividade.py`, `qualidade.py`, `status.py` e histórico de ciclos | Extrair semana de referência por fonte e por canal quando disponível. Explicar o que não foi medido |
| C. Busca | `catalogo.py`, novo `alvos.py`, configuração privada, `db.py` e CLI | Validar, simular, pausar e encerrar em banco temporário. Segundo produto de outra categoria funciona só com dados |
| D. Decisão | `varredura.py`, `alertas.py`, `prioridade.py`, `piloto.py`, `outbox.py` | Alvo sem histórico chega à seleção em sombra. Caminho sem alvo mantém decisões anteriores. Reenvio vencido é descartado |
| E. Pelando e Telegram | Adaptadores, telemetria por canal, `radar_jobs.yaml` e `agenda_windows.py` | Mesma oferta em duas fontes gera uma decisão. Erro parcial aparece. Medir benefício e custo da cadência proposta |
| L. Lives | Prova da seção 5 e ficha de capacidades na matriz | Registrar por capacidade se funciona, é inconclusiva ou inviável. Só implementar adaptador para capacidades demonstradas |
| F. Piloto | `ativacao.py`, `cenarios.py`, `simulacao.py` e manual de operação | Homologar uma busca e um destino por vez, inicialmente com as fontes que passaram. L é pré-requisito só para lives |
| G. Expansão | Segunda categoria, outra loja ou fonte e revisão da matriz | Acrescentar fonte com adaptador e testes, sem regra de marca no motor. Medir ofertas úteis exclusivas antes de manter |

**Interface proposta, ainda indisponível.** Em `python -m radar alvos` prever operações de validar configuração, listar, simular, explicar por oferta, pausar e encerrar. Explicação deve reconstruir total, motivo, versão da regra, bloqueio e próximo passo. Simulação roda em cópia, com relógio fixo e transporte falso. Alterações de ativação passam pela homologação existente.

**Roteiro para iniciar A e B.** Executar na raiz do motor. Conferir no primeiro comando qual é a máquina oficial. Extrair apenas métricas agregadas para o registro privado.

```powershell
python -m radar status
python -m radar piloto
python -m radar fila
python -m radar qualidade-fontes
python -m radar latencia
python -m radar lacunas
python -m radar efetividade
```

Confrontar os resultados com `coletas_ciclo`, os horários efetivos do Windows e o desfecho da fila. Antes do primeiro ajuste, reproduzir em testes o atraso para abrir a sessão, a conversa fora da barra lateral, a confirmação de envio incerta e a janela que atravessa a meia-noite. Depois do ajuste comparar os mesmos cenários e repetir as medições em janelas de mesma duração.

### 7.1. Sprints e revisão independente

Executar uma sprint por vez na trilha principal, de S01 a S12. A S01 mede a situação anterior à correção. A trilha de lives começa com L1 depois da revisão de S01. L2 depende de L1 e S06. As duas só condicionam a entrada de lives no piloto. A inclusão posterior de uma fonte exige observação e revisão próprias.

| Sprint | Bloco | Entrega | Evidência mínima para revisão |
|---|---|---|---|
| S01 | A e B | Diagnóstico reproduzível | Causas reproduzidas e métricas com período, origem e limitações. Sem alteração funcional. |
| S02 | A | Entrega segura no WhatsApp | Destino exato, confirmação de nova saída e tratamento da incerteza comprovados em simulação. |
| S03 | A | Horários, fila e retomada | Mesma regra de janela e validade na decisão, no despacho e nas duas vias de reenvio. |
| S04 | C | Busca por produto e cálculo do limite | Cálculo por modalidade e variante, incluindo limite estrito e frete ausente. |
| S05 | C | Configuração privada e ciclo da busca | Estados, configuração, explicação e migração reversível exercitados em cópia. |
| S06 | D | Decisão por preço-alvo e deduplicação | Alvo sem histórico elegível em sombra, fluxo antigo preservado e uma decisão por oportunidade. |
| S07 | E | Pelando e Telegram por canal | Falha parcial visível, edição reconhecida e lote retomado sem perder itens. |
| S08 | B e E | Cobertura, cadência e custo | Custo e atraso comparados com a referência, sem acelerar consultas reais. |
| S09 | F | Ensaio completo e abertura da sombra | Matriz ensaiada. Para iniciar a contagem, comprovar primeiro ciclo real em sombra. |
| S10 | F | Auditoria da semana em sombra | Sete dias completos, amostra independente e parecer por fonte, com insuficiências explícitas. |
| S11 | F | Piloto controlado e reversão | Escopo e reversão demonstrados. Distinguir preparação, autorização, ativação e entrega. |
| S12 | G | Expansão e fechamento | Segunda categoria e fonte adicional exercitadas, com custo e limites documentados. |
| L1 | L | Prova de viabilidade das lives | Acesso permitido e precisão por capacidade. Sem evidência, registrar resultado inconclusivo. |
| L2 | L | Sessões e ofertas de live | Cobrir somente capacidades demonstradas. Se cabível, limitar a entrada a evidência fornecida pelo comprador. |

O executor entrega um relatório por sprint com versões, arquivos, comandos, testes, resultado de cada critério, limites da evidência, efeitos na operação e forma de reversão. O revisor confere a origem, reproduz os testes e registra o parecer no STATUS. A correção de uma falha volta para revisão na mesma sprint. Pendências de campo podem permitir trabalho independente em cópia, sem liberar uso real.

## 8. Testes e critérios de liberação

| Cenário de teste | Resultado obrigatório |
|---|---|
| Limite estrito, um centavo abaixo, igual e acima | Só o primeiro satisfaz o limite |
| Sem histórico ou queda inferior à política histórica | Alvo válido é elegível sem ganhar selo de mínimo |
| Produto abaixo do teto com frete que estoura o total, ou frete desconhecido | Descartar o primeiro na base entregue e deixar o segundo pendente |
| Pix, parcelamento com juros, cupom já incluído, cupom restrito e desconto máximo | Mostrar totais independentes e aplicar apenas descontos comprovados uma vez |
| Marca parecida, capacidade diferente, variante incompatível, peça isolada ou preço “a partir de” | Zero alerta urgente indevido |
| Oferta exata em duas fontes, postagem editada e repetição após reinício | Um aviso por condição. Mudança relevante recalcula. Preservar evidência anterior |
| Fonte sem hora, link inválido, falha parcial, lista vazia ou bloqueio | Motivos distintos, demais fontes continuam |
| Alvo e histórico simultâneos, orçamento consumido, fonte em sombra, produto silenciado, máquina secundária | Uma decisão, respeitando cada bloqueio inclusive na fila |
| Janela diurna e noturna, virada de data, ciclo perdido, troca de sessão, atraso além da validade | Nenhum envio fora da janela ou expirado |
| Falha antes ou depois de tentar enviar, destino ambíguo, confirmação tardia | Nenhuma mensagem a terceiro, nenhuma repetição automática incerta |
| Pausa, compra encerrada, configuração inválida, migração e reversão | Cancelar pendências afetadas e preservar histórico e demais buscas |

Usar `tests/test_radar_*`, transporte falso, banco temporário, amostras sintéticas e relógio controlado. Antes e depois de mudar código, rodar `python -m unittest discover -s tests`. Comprovar que os testes críticos falham ao remover a proteção correspondente. Rodar `python scripts/central_compras.py checar-segredos --strict` antes de cada commit.

### Como decidir se vale ativar

- **Cobertura.** Comparar leituras válidas com as previstas em cada janela, intervalos mediano e máximo, erros e tempo sem cobertura. Usar `latencia.chance_de_leitura` para estimar efeito da cadência. Essa estimativa não comprova ofertas encontradas.
- **Tempo útil.** Separar publicação, detecção, decisão, envio e abertura quando conhecida. Relatar mediana, percentil 95 e tamanho da amostra. Meta inicial proposta para eventos curtos, até 60 segundos da detecção ao envio em 95% dos casos. Mostrar atraso antes da detecção separadamente. Se não houver amostra suficiente, publicar os tempos individuais.
- **Acerto.** Medir alertas corretos entre os revisados e ofertas detectadas entre as elegíveis de uma amostra independente, com registros manuais ou autorizados e horário. Listar as perdidas conhecidas e por quê. Sem referência, total perdido desconhecido. Não contar leituras repetidas como ofertas únicas.
- **Custo e ganho.** Por fonte, contar oportunidades exclusivas, antecipação em relação às demais, requisições, tempo de máquina e custo por alerta útil. Só acelerar uma fonte se houver ganho medido e margem operacional.
- **Liberação proposta.** Rodar sete dias em sombra da nova busca, sem desligar alertas antigos. Exigir testes aprovados, uma oferta real rastreada até a decisão por fonte a liberar, conferência do destino e zero caso de produto errado, envio duplicado ou expirado na amostra. Sem evidência suficiente manter a fonte em sombra. Revisar divergências antes de homologar. A passagem do tempo nunca ativa envio.

### Como voltar atrás

Pausar primeiro o alvo ou a fonte, invalidar candidatos e reenvios relacionados e verificar a fila. Em risco de envio incorreto, usar a desativação global existente `python -m radar ativacao --desligar` e conferir `python -m radar status`. Restaurar o agendamento anterior, conferir a tarefa real e reverter o bloco afetado. Se a estrutura do banco mudou, testar a reversão com cópia e preservar os registros posteriores. Retomar em sombra e documentar a causa antes de nova homologação.
