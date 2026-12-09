def programa():
    count = 0
    num_locais = input()
    largura_min, largura_max, comprimento_min, comprimento_max, altura_min = readline()
    origem, destino = readline()
    while True:
        try:
            ori, des, max_lar, max_com, max_alt = readline()
            if max_lar >= largura_min and max_com >= comprimento_min and (max_alt >= altura_min):
                count = count + 1
        except:
            break
    return count

def readline():
    return map(int, input().split())
print(programa())
