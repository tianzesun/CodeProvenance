def main():
    result = ''
    for _ in range(2):
        a = input()
        b = input()
        for ch_a, ch_b in zip(a, b):
            if ch_a != ch_b:
                result = f'{ch_a}{ch_b}'
                break
        if result:
            print(result)
        else:
            print('Nenhum')
        return
main()
