# Publicacao dos catalogos Nitrolux e Pienza

A mesma regra de publicacao vale para as duas marcas, planilhas alternativas, exportacoes e feeds de integracao. O cadastro original do ERP continua disponivel no administrativo; a regra impede que registros fora do escopo sejam publicados aos clientes.

- Os 37 codigos removidos na revisao de novembro de 2026 ficam bloqueados mesmo se uma nova carga mudar o nome, a marca ou a categoria.
- Produtos novos sem categoria valida ficam fora do catalogo. As regras de classificacao sao aplicadas antes dessa verificacao, preservando produtos reconhecidos como lampadas, tomadas, interruptores e outras familias comerciais.
- Familias operacionais identificadas na revisao, como sacolas, agendas, catalogos impressos, etiquetas, empilhadeiras e materiais de manutencao, ficam bloqueadas tambem quando chegam com outros codigos ou categorias comerciais.

As regras ficam em `catalog/catalog_policy.py`. A correspondencia das familias usa o inicio do nome e palavras completas para evitar bloquear luminarias que apenas mencionem usos desses materiais na descricao. Um produto comercial novo pode ser publicado quando tiver categoria valida e nao corresponder a um codigo ou familia bloqueada. Liberar um dos codigos excluidos exige revisar explicitamente essa lista.

O filtro e aplicado na saida do servico de catalogo e no caminho otimizado da integracao, incluindo snapshots antigos e novas cargas de ERP. Importacoes nao apagam os registros de origem, e nao contornam a regra de publicacao.
