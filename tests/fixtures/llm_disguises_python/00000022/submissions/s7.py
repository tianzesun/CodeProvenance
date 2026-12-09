def prob():
    caminhos = {}
    locais = int(input())
    y = input().split()
    larg_min = int(y[0])
    larg_max = int(y[1])
    comp_min = int(y[2])
    comp_max = int(y[3])
    alt_min = int(y[4])
    troco_larg_max = {}
    troco_comp_max = {}
    troco_alt = {}
    z = input().split()
    origem = int(z[0])
    destino = int(z[1])
    d = input().split()
    ponto1 = int(d[0])
    ponto2 = int(d[1])
    while ponto1 != -1:
        if ponto1 > locais or ponto2 > locais:
            break
        troco_larg_max[ponto1, ponto2] = int(d[2])
        troco_comp_max[ponto1, ponto2] = int(d[3])
        troco_alt[ponto1, ponto2] = int(d[4])
        verifica(larg_min, larg_max, comp_min, comp_max, alt_min, troco_larg_max, troco_comp_max, troco_alt, caminhos, ponto1, ponto2)
        d = input().split()
        ponto1 = int(d[0])
        if ponto1 == -1:
            return len(caminhos)
        ponto2 = int(d[1])

def verifica(larg_min, larg_max, comp_min, comp_max, alt_min, troco_larg_max, troco_comp_max, troco_alt, caminhos, ponto1, ponto2):
    if troco_larg_max[ponto1, ponto2] >= larg_min:
        if troco_comp_max[ponto1, ponto2] >= comp_min:
            if troco_alt[ponto1, ponto2] >= alt_min:
                caminhos[ponto1, ponto2] = 1
print(prob())
