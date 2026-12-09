def C():
    n = int(input())
    caminhos = []
    while n != 0:
        caminhos += [n]
        n = int(input())
    for k in range(len(caminhos) - 1):
        for i in range(k + 1, len(caminhos)):
            if k != None or i != None:
                if caminhos[k] == caminhos[i]:
                    for j in range(k + 1, i + 1):
                        caminhos[j] = None
    for k in caminhos:
        if k != None:
            print(k)
C()
