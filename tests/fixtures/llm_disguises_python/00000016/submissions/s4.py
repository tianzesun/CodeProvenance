def trabA():
    linha1 = input()
    linha2 = input()
    retorno = None
    for i in range(max(len(linha1), len(linha2))):
        if len(linha1) <= i or len(linha2) <= i:
            retorno = 'Nenhum'
            break
        if linha1[i] != linha2[i]:
            retorno = '%s%s' % (linha1[i], linha2[i])
            break
    if retorno == None:
        print('Nenhum')
    else:
        print(retorno)
if __name__ == '__main__':
    trabA()
